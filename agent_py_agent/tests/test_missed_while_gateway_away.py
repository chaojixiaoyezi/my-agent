"""网关停了几个小时再起来：到点没跑的任务各补跑一次，并给布置的人一条说明，写清从几点漏到几点。"""
from datetime import UTC, datetime

import pytest

from agent_py_agent.agent.scheduler import due_index
from agent_py_agent.agent.scheduler.monitor_attention import (
    MISSED_NAMES_MAX_COUNT,
    MISSED_NOTICE_DELAY_SECONDS,
    clock_text,
    missed_text,
)
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.scheduler.service import _wake_metadata
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import OWNERS, _case


def at(hour, minute=0, day=31):
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC).timestamp()


NEXT_THREE = at(3) + 86400
CRON = {"kind": "cron", "expression": "0 3 * * *"}
BACK = at(8, 10)


@pytest.fixture(params=OWNERS)
def case(request, tmp_path, monkeypatch):
    agent, repo, job = _case(tmp_path, request.param)

    def make(name, schedule, **options):
        return repo.create_job(SchedulerJobCreateRequest(
            name=name, prompt="照常做", thread_id=job["thread_id"], source_task_id="t", schedule=schedule, skill_refs=[],
            source_request_id="r:" + name, now=at(1), **options))[0]["job_id"]

    monkeypatch.setattr(due_index, "time", _Clock)
    remove = repo.due_index.add_gateway_due_consumer(lambda *_: None, lambda *_: None)
    yield agent, repo, make
    remove()


class _Clock:
    """网关在 08:10 登记；别的取时照旧。"""
    from time import monotonic, sleep

    time = staticmethod(lambda: BACK)


def _messages(agent):
    if agent.home_paths.owner_kind == "user":
        return [text for text in agent.delivery_service.sent if "网关停过" in text]
    store = agent.conversation_store
    return [row.content for thread in store.threads.list() for row in store.messages.recent(thread.thread_id, limit=50)
            if "网关停过" in row.content]


def test_everything_missed_runs_once_and_one_message_says_so(case):
    agent, repo, make = case
    jobs = {"巡检": make("巡检", {"kind": "every", "every_seconds": 600, "anchor_at": at(2, 5)}),
            "日报": make("日报", CRON),
            "提醒": make("提醒", {"kind": "at", "at": "2026-12-31T03:30:00Z"})}
    soon = make("早会", {"kind": "cron", "expression": "40 7 * * *"})
    runs = {run["job_id"]: run for run in repo.reserve_due_runs(now=BACK + 5, limit=32)}

    assert {name: runs[job]["scheduled_for"] for name, job in jobs.items()} == {
        "巡检": at(2, 5), "日报": at(3), "提醒": at(3, 30)}
    assert {name: repo.get_job(job)["next_run_at"] for name, job in jobs.items()} == {
        "巡检": at(8, 15), "日报": NEXT_THREE, "提醒": 0}
    # 07:40 的早会还在一小时宽限里，照旧直接跑，不多说一句。
    assert runs[soon]["scheduled_for"] == at(7, 40) and "missed_until" not in runs[soon]
    assert repo.reserve_due_runs(now=BACK + 6, limit=32) == []

    prompt = _wake_metadata(runs[jobs["日报"]])["scheduler_prompt"]
    assert f"原定 {clock_text(at(3))}" in prompt and f"{clock_text(BACK)} 恢复后才补上" in prompt
    assert _wake_metadata(runs[soon])["scheduler_prompt"] == "照常做"

    supervision = agent.scheduler_service.round_supervision
    supervision._flush(BACK + MISSED_NOTICE_DELAY_SECONDS - 1)
    assert _messages(agent) == []
    for later in (0, 1, 300):
        supervision._flush(BACK + MISSED_NOTICE_DELAY_SECONDS + later)
    (message,) = _messages(agent)
    assert f"{clock_text(BACK)} 才恢复" in message and "「早会」" not in message
    assert f"「巡检」（{clock_text(at(2, 5))} 起一直没跑）" in message
    for name, when in (("日报", at(3)), ("提醒", at(3, 30))):
        assert f"「{name}」（原定 {clock_text(when)}）" in message


def test_a_job_told_not_to_run_late_is_only_reported(case):
    agent, repo, make = case
    strict = make("打卡", CRON, misfire_grace_seconds=60)
    assert repo.reserve_due_runs(now=BACK + 5, limit=32) == []
    assert repo.get_job(strict)["next_run_at"] == NEXT_THREE
    agent.scheduler_service.round_supervision._flush(BACK + MISSED_NOTICE_DELAY_SECONDS)
    (message,) = _messages(agent)
    assert f"这些任务错过了，按定好的宽限没有补跑：「打卡」（原定 {clock_text(at(3))}）。" in message


def test_a_job_whose_time_was_changed_is_still_made_up(case):
    """改时间时没提宽限，宽限就按新时间的默认来；留着旧时间的会被当成用户自己定的，错过了不补跑。"""
    _agent, repo, make = case
    moved = make("日报", {"kind": "every", "every_seconds": 600, "anchor_at": at(2, 5)})
    repo.update_job(moved, expected_version=repo.get_job(moved)["version"], patch={"schedule": CRON}, now=at(1, 30))
    (run,) = repo.reserve_due_runs(now=BACK + 5, limit=32)
    assert (run["scheduled_for"], run["missed_until"]) == (at(3), BACK)


def test_a_quiet_monitor_runs_late_without_a_message(case):
    agent, repo, make = case
    make("静音日报", CRON, notice_policy={"notify_on_failure": False})
    assert len(repo.reserve_due_runs(now=BACK + 5, limit=32)) == 1
    agent.scheduler_service.round_supervision._flush(BACK + MISSED_NOTICE_DELAY_SECONDS)
    assert _messages(agent) == []


def test_a_long_list_is_cut_short():
    names = [f"「任务{i}」" for i in range(MISSED_NAMES_MAX_COUNT + 5)]
    text = missed_text([{"missed": name, "made_up": True, "back_at": BACK} for name in names])
    assert names[MISSED_NAMES_MAX_COUNT - 1] in text and names[MISSED_NAMES_MAX_COUNT] not in text and "等共 15 个任务" in text
