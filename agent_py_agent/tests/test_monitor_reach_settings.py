"""监控通知的加急和转告设置：工具参数、拒绝、说明文字、保存形状，以及没有这些设置的监控一个字节不变。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.adapter.feishu_people import PeopleResolution, Person
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.schedule_control import execute_schedule_control
from agent_py_agent.agent.scheduler.delivery_policy import normalize_delivery
from agent_py_agent.agent.scheduler.tool import build_schedule_tool_model_spec
from agent_py_agent.agent.tooling.input_schema import validate_tool_input
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests._monitor_reach import (
    MAIL,
    MEMBER,
    OWNERS,
    PEOPLE,
    PHONE,
    create,
    reach_case,
    schedule,
)

FULL = {"urgent": ["phone"], "notify": {"people": [PHONE, MAIL], "urgent": ["sms"]}}


@pytest.mark.parametrize("owner", OWNERS)
def test_create_stores_the_new_settings_beside_delivery_and_says_what_will_happen(tmp_path, monkeypatch, owner):
    case = reach_case(tmp_path, monkeypatch, owner)
    outcome, payload = schedule(case, "create", delivery={**case.delivery, **FULL})
    assert outcome.ok, payload
    job = case.repo.get_job(payload["job"]["job_id"])
    # 旧版本的 delivery 只认旧字段；新设置放在旁边，名单只有编号和称呼。
    assert normalize_delivery(job["delivery"]) == job["delivery"]
    assert job["delivery_extras"] == {"urgent": ["phone"], "notify": {
        "people": [{"union_id": "on_zhang", "label": "张三"}, {"union_id": "on_li", "label": "李四"}], "urgent": ["sms"]}}
    place = "发到选定的目标" if owner == "tui-admin" else "发回原会话"
    who = "（打给监控创建人）" if owner == "feishu-group" else ""
    said = f"有结果要通知时：{place}并电话加急{who}；另用通知机器人通知 张三、李四（短信加急）；监控自己失败的提醒不加急"
    assert said in payload["settings_summary"]
    assert payload["job"]["notice_summary"] == said
    assert payload["job"]["delivery"]["urgent"] == ["phone"]
    assert payload["job"]["delivery"]["notify"] == {"people": ["张三", "李四"], "urgent": ["sms"]}
    for action, params in (("get", {"job_id": job["job_id"]}), ("get", {"name": "库存检查"}), ("list", {})):
        _outcome, shown = schedule(case, action, **params)
        assert said in json.dumps(shown, ensure_ascii=False), (action, shown)


@pytest.mark.parametrize("owner", OWNERS)
def test_phone_numbers_and_mails_are_never_stored_or_shown(tmp_path, monkeypatch, owner):
    case = reach_case(tmp_path, monkeypatch, owner)
    outcome, payload = schedule(case, "create", delivery={**case.delivery, **FULL})
    assert outcome.ok, payload
    shown = json.dumps([payload, schedule(case, "list")[1], schedule(case, "get", name="库存检查")[1]], ensure_ascii=False)
    assert not [secret for secret in (PHONE, MAIL, "on_zhang", "on_li") if secret in shown]
    saved = "".join(path.read_text(encoding="utf-8", errors="ignore")
                    for path in case.repo.root.rglob("*") if path.is_file())
    assert PHONE not in saved and MAIL not in saved and "on_zhang" in saved


@pytest.mark.parametrize("owner", OWNERS)
def test_unknown_people_refuse_the_whole_creation_with_every_reason(tmp_path, monkeypatch, owner):
    case = reach_case(tmp_path, monkeypatch, owner)
    outcome, payload = schedule(case, "create", delivery={
        **case.delivery, "notify": {"people": [PHONE, "13900005678", "nobody@example.com", "@赵六", "ou_abcdef", "赵六 ou_abcdef"]}})
    assert not outcome.ok and case.repo.list_jobs()[0] == []
    message = json.dumps(payload, ensure_ascii=False)
    for part in ("第 2 个（尾号 5678）：查不到这个人", "第 3 个（邮箱）：查不到这个人", "第 4 个（@赵六）：查不到这个人",
                 "第 5 个：查不到这个人", "第 6 个：查不到这个人", "设置没有保存"):
        assert part in message, message
    assert not [secret for secret in ("13900005678", "nobody@example.com", "ou_abcdef", "尾号 1234") if secret in message]


@pytest.mark.parametrize("owner", OWNERS)
def test_without_access_nothing_is_looked_up_or_saved(tmp_path, monkeypatch, owner):
    case = reach_case(tmp_path, monkeypatch, owner)
    case.access.reason = "管理员没有允许这位用户通过通知机器人通知别人"
    outcome, payload = schedule(case, "create", delivery={**case.delivery, "notify": {"people": [PHONE]}})
    assert not outcome.ok and case.repo.list_jobs()[0] == [] and case.lookups == []
    assert "现在不能用通知机器人通知别人，设置没有保存：管理员没有允许这位用户" in json.dumps(payload, ensure_ascii=False)
    assert case.access.askers == [None if owner == "tui-admin" else "ou_creator"]


def test_a_missing_notify_bot_is_said_before_saving(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "feishu-user", notify=False)
    outcome, payload = schedule(case, "create", delivery={"mode": "origin", "notify": {"people": [PHONE], "urgent": ["phone"]}})
    assert not outcome.ok and case.repo.list_jobs()[0] == []
    assert "通知机器人不支持电话加急" in json.dumps(payload, ensure_ascii=False)


@pytest.mark.parametrize(("bad", "said"), [
    ({"urgent": "phone"}, "delivery.urgent 只能填"),
    ({"urgent": ["call"]}, "delivery.urgent 只能填"),
    ({"urgent_on_failure": True}, "需要同时填 delivery.urgent"),
    ({"urgent": ["phone"], "urgent_on_failure": "yes"}, "必须是 true 或 false"),
    ({"notify": {"people": []}, "urgent": ["phone"], "mode": "local"}, "没有消息可以加急"),
    ({"notify": {"people": [PHONE], "text": "x"}}, "只有 people 和 urgent 两项"),
    ({"notify": {"people": [""]}}, "要写 1 到 16 个人，每项是姓名、手机号、邮箱，或 @ 当前聊天里的成员"),
    ({"notify": {"people": [f"1380000{i:04d}" for i in range(17)]}}, "要写 1 到 16 个人"),
    ({"notify": {"urgent": ["sms"]}}, "要写 1 到 16 个人"),
    ({"notify": {"people": [PHONE], "urgent": ["call"]}}, "delivery.notify.urgent 只能填"),
    ({"mood": "x"}, "delivery 字段无效"),
])
def test_wrong_settings_are_refused_in_plain_chinese(tmp_path, monkeypatch, bad, said):
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    outcome, payload = schedule(case, "create", delivery={"mode": "origin", **bad})
    assert not outcome.ok and said in json.dumps(payload, ensure_ascii=False), payload
    assert case.repo.list_jobs()[0] == [] and outcome.effect_outcome == "not_started"


def test_the_way_of_notice_is_only_needed_when_it_is_changed(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    job = create(case, {})
    outcome, payload = schedule(case, "update_delivery", job_id=job["job_id"], delivery={"reply_policy": "explicit"})
    assert not outcome.ok and "delivery 要写 mode" in json.dumps(payload, ensure_ascii=False)
    outcome, payload = schedule(case, "update_delivery", job_id=job["job_id"], delivery={"urgent": ["phone"]})
    assert outcome.ok and case.repo.get_job(job["job_id"])["delivery"] == job["delivery"], payload


def test_a_tui_only_target_refuses_urgent_and_names_two_ways_out(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "tui-admin")
    outcome, payload = schedule(case, "create", delivery={"mode": "origin", "urgent": ["phone"]})
    message = json.dumps(payload, ensure_ascii=False)
    assert not outcome.ok and case.repo.list_jobs()[0] == []
    assert "不支持电话加急（本机 TUI 会话不能加急）" in message and "delivery_targets" in message and "delivery.notify" in message
    # 本机会话照样可以转告别人。
    outcome, payload = schedule(case, "create", delivery={"mode": "origin", "notify": {"people": [PHONE]}})
    assert outcome.ok, payload


def test_a_target_that_is_no_longer_bound_is_refused_with_the_known_reason(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space.admin_channel_identity import remove_admin_channel_identity

    case = reach_case(tmp_path, monkeypatch, "tui-admin")
    job = create(case, {})
    remove_admin_channel_identity(case.agent.home_paths.root, "feishu", "ou_admin")
    outcome, payload = schedule(case, "update_delivery", job_id=job["job_id"], delivery={"urgent": ["phone"]})
    assert not outcome.ok and outcome.error_code == "SCHEDULE_DELIVERY_TARGET_UNAUTHORIZED", payload
    assert "delivery_extras" not in case.repo.get_job(job["job_id"])


def test_a_monitor_whose_chat_is_gone_cannot_ring_there(tmp_path, monkeypatch):
    from agent_py_agent.agent.scheduler.delivery_extras import require_ringable
    from agent_py_agent.agent.scheduler.schedule import ScheduleValidationError

    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    job = create(case, {})
    with pytest.raises(ScheduleValidationError, match="不支持电话加急"):
        require_ringable(case.agent, job["delivery"], {**job, "source_thread_id": "thread-gone"}, ["phone"], asked=True)


def test_a_group_monitor_without_a_known_creator_cannot_ring(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "feishu-group")
    job = create(case, {})
    with case.repo._mutation_scope() as (store, admission):
        store["jobs"][job["job_id"]]["creator"] = None
        case.repo._write_store_unlocked(store, admission)
    from agent_py_agent.agent.scheduler.delivery_extras import require_ringable
    from agent_py_agent.agent.scheduler.schedule import ScheduleValidationError

    with pytest.raises(ScheduleValidationError, match="没有可确认的创建人"):
        require_ringable(case.agent, job["delivery"], case.repo.get_job(job["job_id"]), ["phone"], asked=True)


@pytest.mark.parametrize("owner", OWNERS)
def test_update_keeps_what_is_not_mentioned_and_cancels_only_on_request(tmp_path, monkeypatch, owner):
    case = reach_case(tmp_path, monkeypatch, owner)
    job = create(case, {**FULL, "urgent_on_failure": True})
    identifier = job["job_id"]

    def change(**delivery):
        outcome, payload = schedule(case, "update_delivery", job_id=identifier, delivery=delivery)
        assert outcome.ok, payload
        return case.repo.get_job(identifier).get("delivery_extras"), payload

    # 只改通知方式：加急和名单都还在；只写新设置：通知方式不变。
    assert change(**case.delivery)[0] == job["delivery_extras"]
    kept, _ = change(urgent=["app", "sms"])
    assert kept == {**job["delivery_extras"], "urgent": ["app", "sms"]}
    assert case.repo.get_job(identifier)["delivery"] == job["delivery"]
    # 已在名单里的人按称呼保留，只去查新加的人。
    case.lookups.clear()
    added, _ = change(notify={"people": ["张三", MEMBER]})
    assert added["notify"] == {"people": [{"union_id": "on_zhang", "label": "张三"}, {"union_id": "on_wang", "label": "王五"}],
                               "urgent": ["sms"]}
    assert case.lookups == [(MEMBER,)]
    quiet, _ = change(notify={"urgent": []})
    assert quiet["notify"] == {"people": added["notify"]["people"]}
    alone, _ = change(notify={"people": []})
    assert "notify" not in alone
    # 取消加急时失败加急一起取消，记录里不留空字段。
    gone, payload = change(urgent=[])
    assert gone is None and "delivery_extras" not in case.repo.get_job(identifier)
    assert "notice_summary" not in payload["job"]


def test_a_monitor_changed_to_archive_only_keeps_urgent_for_later_and_says_so(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    job = create(case, FULL)
    outcome, payload = schedule(case, "update_delivery", job_id=job["job_id"], delivery={"mode": "local"})
    assert outcome.ok, payload
    assert payload["job"]["notice_summary"] == ("有结果要通知时：本人只留档，不加急（设置的电话加急在恢复通知后生效）；"
                                                "另用通知机器人通知 张三、李四（短信加急）")
    outcome, payload = schedule(case, "update_delivery", job_id=job["job_id"], delivery={"mode": "origin"})
    assert outcome.ok and "发回原会话并电话加急" in payload["job"]["notice_summary"]


def test_moving_an_urgent_monitor_to_a_place_that_cannot_ring_is_refused(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "tui-admin")
    job = create(case, {"urgent": ["phone"]})
    outcome, payload = schedule(case, "update_delivery", job_id=job["job_id"], delivery={"mode": "origin"})
    assert not outcome.ok and "不支持电话加急" in json.dumps(payload, ensure_ascii=False)
    assert case.repo.get_job(job["job_id"])["delivery"] == job["delivery"]


@pytest.mark.parametrize("owner", OWNERS)
def test_a_web_page_can_save_the_settings_it_read(tmp_path, monkeypatch, owner):
    """网页入口读到什么就能写回什么：没改的加急和名单不变，不重新查人，也不因为使用权已收回而存不了别的改动。"""
    from agent_py_agent.agent.plugin_host.contracts import decode_call
    from agent_py_agent.agent.scheduler.tool import ScheduleTool

    case = reach_case(tmp_path, monkeypatch, owner)
    job = create(case, {**FULL, "urgent_on_failure": True})
    page = ScheduleTool(case.agent, host_authorizer=lambda _job, _action: None)
    read = json.loads(page.execute({"action": "get", "job_id": job["job_id"]}).output)["job"]["delivery"]
    case.lookups.clear()
    case.access.reason = "使用权已收回"
    changed = {**{key: value for key, value in read.items() if key != "targets"}, "mode": "local"}
    call = decode_call(json.dumps({"schema": "plugin_host_call.v2", "action": "monitors.delivery.update",
        "idempotency_key": "web-delivery-update-0001", "payload": {"monitor_id": job["job_id"],
            "expected_version": case.repo.get_job(job["job_id"])["version"], "delivery_policy": changed}}).encode())
    outcome = page.execute({"action": "update_delivery", "job_id": job["job_id"], "delivery_policy": changed})
    assert call.action == "monitors.delivery.update" and outcome.ok, outcome.output
    after = case.repo.get_job(job["job_id"])
    assert after["delivery"] == {"mode": "local"} and after["delivery_extras"] == job["delivery_extras"] and case.lookups == []


@pytest.mark.parametrize("owner", ["feishu-user", "feishu-group"])
def test_slash_views_show_the_settings_and_slash_edits_keep_them(tmp_path, monkeypatch, owner):
    case = reach_case(tmp_path, monkeypatch, owner)
    job = create(case, FULL)
    chat = "oc_team" if owner == "feishu-group" else "oc_direct"
    space = OwnerIdentity.provider_group("feishu", "oc_team") if owner == "feishu-group" else OwnerIdentity.provider_user("feishu", "ou_creator")
    scope = GatewayControlScope("ou_creator", "feishu", chat, resolved_owner=space)
    detail = execute_schedule_control(case.agent, parse_conversation_control(f"/schedule {job['alias']}"), scope)
    assert detail.ok and "另用通知机器人通知 张三、李四（短信加急）" in detail.message, detail
    changed = execute_schedule_control(case.agent, parse_conversation_control(f"/schedule notify {job['alias']} local"), scope)
    assert changed.ok and "在恢复通知后生效" in changed.message, changed
    after = case.repo.get_job(job["job_id"])
    assert after["delivery"] == {"mode": "local"} and after["delivery_extras"] == job["delivery_extras"]


def test_two_people_with_the_same_label_stay_distinguishable(tmp_path, monkeypatch):
    from agent_py_agent.agent.adapter import feishu_people

    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    monkeypatch.setattr(feishu_people, "resolve_people", lambda _agent, refs: PeopleResolution(
        tuple(Person(f"on_{ref}", "尾号 1234", "phone") for ref in refs)))
    job = create(case, {"notify": {"people": ["13800001234", "13900001234"]}})
    assert [person["label"] for person in job["delivery_extras"]["notify"]["people"]] == ["尾号 1234（第 1 位）", "尾号 1234（第 2 位）"]


@pytest.mark.parametrize("owner", OWNERS)
def test_monitors_without_the_settings_keep_their_exact_records_and_texts(tmp_path, monkeypatch, owner):
    case = reach_case(tmp_path, monkeypatch, owner)
    job = create(case, {})
    text = json.dumps(job, ensure_ascii=False)
    assert "delivery_extras" not in text and "notice_outcomes" not in text
    case.agent.scheduler_service.enqueue_ready_runs(now=job["next_run_at"])
    (signal,) = case.agent.conversation_store.wakes.pending()
    run = case.repo.get_active_run(signal.root_task_id)
    assert "delivery_extras" not in run and signal.metadata["scheduler_prompt"] == job["prompt"]
    _outcome, shown = schedule(case, "get", job_id=job["job_id"])
    assert "notice_summary" not in shown["job"] and set(shown["job"]["delivery"]) <= {"mode", "targets"}


def test_the_create_fingerprint_only_changes_with_the_settings(tmp_path, monkeypatch):
    """同一请求号重放旧监控时要对得上旧指纹：没有新设置，指纹里就没有新字段。"""
    import hashlib

    from agent_py_agent.agent.scheduler.repository import (
        SchedulerJobCreateRequest,
        _new_job_payload,
    )

    request = {"name": "库存检查", "prompt": "检查库存", "thread_id": "thread-1", "now": 900,
               "schedule": {"kind": "every", "every_seconds": 600, "anchor_at": 1000, "timezone": "UTC"}, "delivery": {"mode": "origin"}}
    plain = _new_job_payload(owner={"id": "o"}, request=SchedulerJobCreateRequest(**request), now=900)
    fields = {key: plain[key] for key in ("name", "prompt", "thread_id", "schedule", "skill_refs", "policy", "execution",
                                          "execution_target", "precheck", "delivery", "credential_targets")}
    expected = hashlib.sha256(json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert plain["create_fingerprint"] == expected
    urgent = _new_job_payload(owner={"id": "o"}, now=900, request=SchedulerJobCreateRequest(
        **request, delivery_extras={"urgent": ["phone"]}))
    assert urgent["create_fingerprint"] != expected


def test_the_tool_schema_is_closed_and_tells_the_model_when_not_to_ring():
    spec = build_schedule_tool_model_spec()
    example = {"action": "update_delivery", "job_id": "job_1", "delivery": {**FULL, "urgent_on_failure": True}}
    assert validate_tool_input(example, spec.input_schema).ok
    assert not validate_tool_input({**example, "delivery": {"ring": True}}, spec.input_schema).ok
    assert "仅用户明说才填" in spec.description and "短信电话花钱吵人" in spec.description
    assert "姓名/手机号/邮箱/@成员" in spec.input_schema["properties"]["delivery"]["properties"]["notify"]["description"]
    assert "用action=settle（job_id、decision）" in spec.description  # 不能写得像另有一个叫 settle 的工具


def test_a_person_can_be_named_and_a_name_that_is_not_enough_is_answered(tmp_path, monkeypatch):
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    outcome, payload = schedule(case, "create", delivery={"mode": "origin", "notify": {"people": ["赵六（研发部）", PHONE]}})
    assert not outcome.ok and "第 1 个（赵六（研发部））：查不到这个人" in json.dumps(payload, ensure_ascii=False)
    monkeypatch.setitem(PEOPLE, "赵六（研发部）", ("on_zhao", "赵六（研发部）"))
    job = create(case, {"notify": {"people": ["赵六（研发部）", PHONE]}})
    assert [person["label"] for person in job["delivery_extras"]["notify"]["people"]] == ["赵六（研发部）", "张三"]
