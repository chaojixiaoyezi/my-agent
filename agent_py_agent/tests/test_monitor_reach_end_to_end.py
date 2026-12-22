"""监控的加急和转告接上真实投递：两个飞书应用、真实 HTTP 请求（本机替身），看飞书到底收到了什么。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.conversation.background_delivery import flush_attention
from agent_py_agent.agent.scheduler import notice_reach
from agent_py_agent.tests._fake_feishu import fake_feishu
from agent_py_agent.tests._monitor_reach import (
    CREATOR,
    MAIL,
    OWNERS,
    PHONE,
    TARGET,
    create,
    heard,
    pending,
    reach_case,
    run_round,
)

BOTS = {"feishu_app_id": "cli_agent", "feishu_app_secret": "agent-secret",
        "feishu_notify_app_id": "cli_notify", "feishu_notify_app_secret": "notify-secret"}
FULL = {"urgent": ["phone"], "notify": {"people": [PHONE, MAIL], "urgent": ["sms"]}}


@pytest.fixture
def feishu(monkeypatch):
    with fake_feishu(monkeypatch, apps={"cli_agent": "agent-secret", "cli_notify": "notify-secret"}) as service:
        yield service


def _sent(feishu, app):
    return [(call.query["receive_id_type"], call.body["receive_id"]) for call in feishu.of("send") if call.app == app]


@pytest.mark.parametrize("owner", OWNERS)
def test_a_finding_rings_the_creator_and_reaches_two_people_through_the_other_bot(tmp_path, monkeypatch, feishu, owner):
    case = reach_case(tmp_path, monkeypatch, owner, bots=BOTS)
    row = run_round(case, create(case, FULL))
    assert row["status"] == "done" and row["delivery_status"] == "sent", row
    kind = "chat_id" if owner == "feishu-group" else "open_id"
    assert _sent(feishu, "cli_agent") == [(kind, TARGET[owner])]
    assert sorted(_sent(feishu, "cli_notify")) == [("union_id", "on_li"), ("union_id", "on_zhang")]
    rings = {(app, how, id_type, people) for app, _message, how, id_type, people in feishu.rings()}
    assert len(feishu.rings()) == 3 and rings == {("cli_agent", "phone", "open_id", (CREATOR[owner],)),
        ("cli_notify", "sms", "union_id", ("on_zhang",)), ("cli_notify", "sms", "union_id", ("on_li",))}
    outcome = row["notice_outcomes"]
    assert outcome["rings"]["result"][0]["text"] == "电话加急已打出"
    assert [(person["label"], person["status"], person["rings"][0]["text"]) for person in outcome["people"][""]] == [
        ("张三", "sent", "短信加急已发出"), ("李四", "sent", "短信加急已发出")]


@pytest.mark.parametrize("owner", OWNERS)
def test_no_quota_left_is_told_once_and_never_called_again(tmp_path, monkeypatch, feishu, owner):
    feishu.script = {"urgent_phone": [(400, {"code": 230024})] * 5}
    case = reach_case(tmp_path, monkeypatch, owner, bots=BOTS)
    job = create(case, {"urgent": ["phone"]})
    row = run_round(case, job)
    for _ in range(2):
        flush_attention(case.agent, job["job_id"])
    assert row["delivery_status"] == "sent" and row["notice_outcomes"]["rings"]["result"][0]["status"] == "rejected"
    texts = [json.loads(call.body["content"]) for call in feishu.of("send")]
    assert len([text for text in texts if "公司的加急额度用完了" in json.dumps(text, ensure_ascii=False)]) == 1
    assert len(feishu.of("urgent_phone")) == 1 and pending(case, job, "notice_unreached") == []


def test_a_person_outside_the_notify_bots_range_is_settled_and_the_creator_hears_why(tmp_path, monkeypatch, feishu):
    def refuse_li(call):
        return (400, {"code": 230013}) if call.body["receive_id"] == "on_li" else "usual"

    feishu.script = {"send": [refuse_li] * 6}
    case = reach_case(tmp_path, monkeypatch, "feishu-user", bots=BOTS)
    row = run_round(case, create(case, FULL))
    people = {person["label"]: person["status"] for person in row["notice_outcomes"]["people"][""]}
    assert people == {"张三": "sent", "李四": "refused"}
    texts = [json.dumps(json.loads(call.body["content"]), ensure_ascii=False) for call in feishu.of("send") if call.app == "cli_agent"]
    assert len([text for text in texts if "没有通知到 李四" in text]) == 1, texts
    assert heard is not None


def test_a_crash_after_the_ring_leaves_one_ring_and_one_message(tmp_path, monkeypatch, feishu):
    """进程在记下加急结果之前没了：重新进入时宿主投递交还原回执和原结果，飞书没有第二次调用。"""
    class Killed(BaseException):
        pass

    def killed(*_args, **_kwargs):
        raise Killed

    case = reach_case(tmp_path, monkeypatch, "feishu-user", bots=BOTS)
    job = create(case, FULL)
    with monkeypatch.context() as crash:
        crash.setattr(notice_reach, "_settle_people", killed)
        with pytest.raises(Killed):
            run_round(case, job)
    calls = len(feishu.calls)
    assert len(pending(case, job)) == 1
    notice_reach.send_people_notices(case.agent, job["job_id"], case.transport)
    assert len(feishu.calls) == calls and pending(case, job) == []
    from agent_py_agent.tests._monitor_reach import latest

    assert [person["status"] for person in latest(case, job)["notice_outcomes"]["people"][""]] == ["sent", "sent"]
