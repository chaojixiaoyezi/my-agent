"""监控的加急和转告接上真实投递：两个飞书应用、真实 HTTP 请求（本机替身），看飞书到底收到了什么。"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.conversation.background_delivery import flush_attention
from agent_py_agent.agent.scheduler import notice_reach
from agent_py_agent.agent.scheduler.dispatch import _AttentionWake
from agent_py_agent.tests._fake_feishu import fake_feishu
from agent_py_agent.tests._monitor_reach import (
    CREATOR,
    MAIL,
    OWNERS,
    PHONE,
    TARGET,
    create,
    latest,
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
    assert [person["status"] for person in latest(case, job)["notice_outcomes"]["people"][""]] == ["sent", "sent"]


# 子进程跑到指定位置就用 os._exit 直接没了，等同被强制结束：不走任何清理，只剩磁盘上的账和飞书已经收到的请求。
KILLED_RUN = """
import os, sys
from pathlib import Path
import pytest
from agent_py_agent.agent.adapter import feishu
from agent_py_agent.agent.conversation import background_delivery, runtime
from agent_py_agent.agent.scheduler import notice_reach
from agent_py_agent.tests import _monitor_reach as reach
from agent_py_agent.tests.test_monitor_reach_end_to_end import BOTS, FULL

root, base, point = sys.argv[1:]
patch = pytest.MonkeyPatch()
patch.setattr(feishu, "_FEIHSU_API_BASE", base)
case = reach.reach_case(Path(root), patch, "feishu-user", bots=BOTS)
job = reach.create(case, FULL)

def die(*_args, **_kwargs):
    os._exit(9)

def die_after(function):
    def killed(*args, **kwargs):
        function(*args, **kwargs)
        os._exit(9)
    return killed

def die_once_people_are_told(*_args, **_kwargs):
    # 转告在另一个线程里发：等它发完再死，否则死在哪一步全凭机器快慢。正在发的那条由 people_sent 和投递测试覆盖。
    case.senders.settle()
    os._exit(9)

def busy(*_args, **_kwargs):
    raise BlockingIOError(11, "synthetic store lock busy")

module, name, killed = {
    "before_people": (notice_reach, "queue_people", die),
    "people_queued": (notice_reach, "queue_people", die_after(notice_reach.queue_people)),
    "message_sent": (notice_reach, "record_rings", die),
    "rings_recorded": (notice_reach, "record_rings", die_after(notice_reach.record_rings)),
    "reply_frozen": (background_delivery, "_commit_background_response", die_once_people_are_told),
    "people_sent": (notice_reach, "_settle_people", die),
    "ledger_busy": (runtime, "_finish_scheduler_wake_claim", die),
    "close_owed": (case.repo, "finish_run", busy),
}[point]
patch.setattr(module, name, killed)
if point == "ledger_busy":
    patch.setattr(case.repo, "update_job_attention", busy)
try:
    reach.run_round(case, job)
except BlockingIOError:
    case.senders.settle()
    os._exit(9)
"""


# ledger_busy：监控账一直写不进去，主通知发完、这一轮还没收口就被杀；转告只记在冻结的回复里。
# close_owed：都发完了，收口被拒绝、还欠着时进程没了：欠账随进程消失，按原有的死亡恢复处理。
POINTS = ("before_people", "people_queued", "message_sent", "rings_recorded", "reply_frozen", "ledger_busy", "close_owed", "people_sent")


@pytest.mark.parametrize("point", POINTS)
def test_a_killed_process_rings_nobody_twice_and_forgets_nobody_on_the_books(tmp_path, monkeypatch, feishu, point):
    """被强制结束的一轮由下一个进程接着走完：创建人和名单里的每个人都只收到一次、只响一次；没有人被要求回答结果。"""
    child = subprocess.run([sys.executable, "-c", KILLED_RUN, str(tmp_path), feishu.base, point],
                           cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True)
    assert child.returncode == 9, child.stderr[-3000:]
    case = reach_case(tmp_path, monkeypatch, "feishu-user", bots=BOTS)
    # 答复存下之前没的才重新问一次模型；存下之后只补没做完的，不再问。最后一次是下一轮，它没有发现。
    answers = [*(["库存只剩 3 件"] if point in ("before_people", "people_queued") else []), ""]
    asked = []
    case.agent.backend.generate = lambda *_args, **_kwargs: ModelResponse(
        text=asked.append(1) or answers[len(asked) - 1], backend="scheduler-test")
    (job,), _errors = case.repo.list_jobs()
    # 随进程消失的那次尝试要隔 30 秒才重来，之后才轮到下一轮；多走几步也不能多发。
    for step in (0, 1, 31, 62, 93):
        case.agent.scheduler_service.enqueue_ready_runs(now=float(job["next_run_at"]) + step)
        case.scheduler.tick(now=float(job["next_run_at"]) + step)
        _AttentionWake(job["job_id"]).publish(case.agent.scheduler_service)
        case.senders.settle()
        flush_attention(case.agent, job["job_id"])
    # 发送途中没的那条用同一个 uuid 再发一次，飞书只显示一条：数看得见的消息，不数请求。
    visible = {(call.app, call.body["receive_id"], call.body["uuid"]) for call in feishu.of("send")}
    assert sorted(message[:2] for message in visible) == [
        ("cli_agent", "ou_creator"), ("cli_notify", "on_li"), ("cli_notify", "on_zhang")]
    assert sorted((app, how, people) for app, _message, how, _id_type, people in feishu.rings()) == [
        ("cli_agent", "phone", ("ou_creator",)), ("cli_notify", "sms", ("on_li",)), ("cli_notify", "sms", ("on_zhang",))]
    rows, _errors = case.repo.history(job_id=job["job_id"], limit=10)
    following, killed = sorted(rows, key=lambda row: -row["scheduled_for"])
    assert (killed["status"], killed["delivery_status"], following["status"], len(asked)) == ("done", "sent", "done", len(answers))
    people = killed["notice_outcomes"]["people"][""]
    assert [person["status"] for person in people] == ["sent", "sent"] and pending(case, job) == []
