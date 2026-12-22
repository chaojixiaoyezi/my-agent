"""收口写不进账时，监控不能停在"运行中"：由原进程在同一唤醒的下一次领取先补写，不再执行，也不再发送。"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager, suppress
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.backends.errors import ProviderTransientError
from agent_py_agent.agent.common.owner_write_errors import BackgroundCommitRefused
from agent_py_agent.agent.conversation import runtime
from agent_py_agent.agent.conversation.background_shutdown import BackgroundAdmissionClosed
from agent_py_agent.agent.delivery.registry import NOTIFY_CHANNEL
from agent_py_agent.agent.scheduler import service as scheduler_service
from agent_py_agent.agent.scheduler.repository import SchedulerStoreBusyError
from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaExceeded
from agent_py_agent.tests import test_monitor_reach_scripts as scripts
from agent_py_agent.tests._monitor_reach import (
    MAIL,
    OWNERS,
    PHONE,
    TARGET,
    create,
    heard,
    reach_case,
    schedule,
)

make = scripts.make
NOTIFY = {"people": [PHONE, MAIL], "urgent": ["sms"]}
FULL = {"urgent": ["phone"], "notify": NOTIFY}
FINDING = "库存只剩 3 件"
ERRORS = {
    "busy": SchedulerStoreBusyError("synthetic", error_code="SCHEDULER_STORE_BUSY"),
    "quota": OwnerQuotaExceeded(SimpleNamespace(used_bytes=9, projected_bytes=10, max_bytes=9)),
    "disk": OSError(28, "synthetic"),
}


def _refuse(monkeypatch, case, name, error, times):
    """账本接下来拒绝这种写入 times 次，之后恢复正常。"""
    real, state = getattr(case.repo, name), SimpleNamespace(left=times, refused=0)

    def write(*args, **kwargs):
        if state.left:
            state.left, state.refused = state.left - 1, state.refused + 1
            raise error
        return real(*args, **kwargs)

    monkeypatch.setattr(case.repo, name, write)
    return state


def _tick(case, now, error=None):
    """走一拍；被拒绝的写入从这一拍抛出来，真实网关里由车道记日志后继续。"""
    with suppress(*([type(error)] if error else [])):
        case.agent.scheduler_service.enqueue_ready_runs(now=now)
        case.scheduler.tick(now=now)
    case.senders.settle()


def _model(case, *texts):
    """按顺序答复；答完之后每轮都没有新发现。返回已经调用的次数。"""
    calls = []

    def generate(*_args, **_kwargs):
        calls.append(1)
        return ModelResponse(text=texts[len(calls) - 1] if len(calls) <= len(texts) else "", backend="scheduler-test")

    case.agent.backend.generate = generate
    return calls


def _rows(case, job):
    rows, errors = case.repo.history(job_id=job["job_id"], limit=20)
    assert errors == []
    return rows


def _active(case, job):
    return [run for run in case.repo._store_snapshot()["runs"].values() if run["job_id"] == job["job_id"]]


def _everybody_heard_once(case, owner, text=FINDING):
    assert [message for message in case.transport.messages if text in message[2]].count(("feishu", TARGET[owner], text)) == 1
    assert sorted(target for channel, target, content in case.transport.messages if channel == NOTIFY_CHANNEL and text in content) == [
        "on_li", "on_zhang"]
    assert sorted(ring[:3] for ring in case.transport.rings) == sorted([
        ("feishu", TARGET[owner], "phone"), (NOTIFY_CHANNEL, "on_li", "sms"), (NOTIFY_CHANNEL, "on_zhang", "sms")])


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("error", list(ERRORS))
@pytest.mark.parametrize("times", [1, 3])
def test_a_refused_close_is_written_later_without_a_second_run_or_message(tmp_path, monkeypatch, owner, error, times):
    case = reach_case(tmp_path, monkeypatch, owner)
    job, thought = create(case, FULL), _model(case, FINDING, "库存只剩 2 件")
    due, refusal = float(job["next_run_at"]), _refuse(monkeypatch, case, "finish_run", ERRORS[error], times)
    _tick(case, due, ERRORS[error])
    assert refusal.refused == 1 and [run["status"] for run in _active(case, job)] == ["running"]
    for step in (61, 122, 183):
        _tick(case, due + step)
    assert refusal.left == 0
    (row,) = _rows(case, job)
    assert (row["status"], row["error_code"], row["delivery_status"]) == ("done", "", "sent") and FINDING in row["response"]
    assert len(thought) == 1 and heard(case) == [] and case.transport.texts() == [FINDING]
    _everybody_heard_once(case, owner)
    assert _active(case, job) == [] and case.agent.conversation_store.wakes.pending() == []
    assert not scheduler_service.close_owed(row["run_id"])
    _tick(case, due + 600)
    assert len(thought) == 2 and [round_["scheduled_for"] for round_ in _rows(case, job)] == [due + 600, due]
    assert case.transport.texts() == [FINDING, "库存只剩 2 件"]


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("times", [1, 3])
@pytest.mark.parametrize("broken", ["provider", "admission", "commit"])
def test_a_refused_hand_back_runs_the_round_exactly_once_afterwards(tmp_path, monkeypatch, owner, times, broken):
    """这一轮没跑成、要交还领取，交还也写不进：补上交还之后照常跑一次，只跑一次。"""
    case = reach_case(tmp_path, monkeypatch, owner)
    job, thought = create(case, FULL), _model(case, FINDING)
    due, busy = float(job["next_run_at"]), ERRORS["busy"]
    refusal, execute, attempts = _refuse(monkeypatch, case, "release_run_claim", busy, times), runtime._execute_wake_signal, []
    first = {"provider": ProviderTransientError("synthetic"), "admission": BackgroundAdmissionClosed("synthetic"),
             "commit": BackgroundCommitRefused("synthetic")}[broken]

    def execute_once(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise first
        return execute(*args, **kwargs)

    monkeypatch.setattr(runtime, "_execute_wake_signal", execute_once)
    _tick(case, due, busy)
    assert refusal.refused == 1 and [run["status"] for run in _active(case, job)] == ["claimed"]
    for step in (61, 122, 183, 244):
        _tick(case, due + step)
    (row,) = _rows(case, job)
    assert row["status"] == "done" and len(attempts) == 2 and len(thought) == 1 and heard(case) == []
    _everybody_heard_once(case, owner)
    assert _active(case, job) == [] and case.agent.conversation_store.wakes.pending() == []


@pytest.mark.parametrize("owner", scripts.SCRIPT_OWNERS)
@pytest.mark.parametrize("error", list(ERRORS))
@pytest.mark.parametrize("times", [1, 2, 3])
@pytest.mark.parametrize("finding", [FINDING, ""])
def test_a_monitor_without_a_model_closes_late_and_runs_its_script_once(make, monkeypatch, owner, error, times, finding):
    case, job = make(owner, {"finding": finding}, extras=FULL if finding else {"mode": "origin", "reply_policy": "explicit"})
    due, started, start = float(job["next_run_at"]), [], case.repo.record_target_start
    monkeypatch.setattr(case.repo, "record_target_start", lambda *args: (started.append(1), start(*args))[1])
    refusal = _refuse(monkeypatch, case, "finish_run", ERRORS[error], times)
    for step in (0, 1, 61, 122, 183, 244):
        _tick(case, due + step, ERRORS[error])
    assert refusal.left == 0 and len(started) == 1
    (row,) = _rows(case, job)
    assert (row["status"], row["error_code"]) == ("done", "") and row["model_call_count"] == 0 and heard(case) == []
    if finding:
        (main,) = case.transport.texts()
        assert finding in main and case.transport.texts(NOTIFY_CHANNEL) == [main, main] and len(case.transport.rings) == 3
    else:
        assert case.transport.messages == []
    assert _active(case, job) == [] and case.agent.conversation_store.wakes.pending() == []
    _tick(case, due + 600)
    _tick(case, due + 601)
    assert len(started) == 2 and [round_["scheduled_for"] for round_ in _rows(case, job)] == [due + 600, due]


@pytest.mark.parametrize("owner", scripts.SCRIPT_OWNERS)
def test_a_busy_lock_refuses_the_close_and_the_hand_back_of_a_script_round(make, monkeypatch, owner):
    """锁真的忙的时候，收口和随后的交还都写不进：没有模型的监控也不能停在"运行中"。"""
    case, job = make(owner, {"finding": FINDING}, extras=FULL)
    due, state = float(job["next_run_at"]), SimpleNamespace(left=0, begun=False)
    finish, real_scope = case.repo.finish_run, case.repo._mutation_scope

    def busy_from_here(*args, **kwargs):
        state.left, state.begun = state.left if state.begun else 2, True
        return finish(*args, **kwargs)

    @contextmanager
    def busy_scope(**options):
        if state.left:
            state.left -= 1
            raise ERRORS["busy"]
        with real_scope(**options) as opened:
            yield opened

    monkeypatch.setattr(case.repo, "finish_run", busy_from_here)
    monkeypatch.setattr(case.repo, "_mutation_scope", busy_scope)
    for step in (0, 1, 61, 122, 183, 600, 601, 1200, 1201, 3600):
        _tick(case, due + step, ERRORS["busy"])
    rows = _rows(case, job)
    assert state.begun and state.left == 0 and [run["scheduled_for"] - due for run in _active(case, job)] == []
    assert [row["status"] for row in rows if row["scheduled_for"] in (due, due + 600)] == ["done", "done"]
    assert len([text for text in case.transport.texts() if FINDING in text]) == len([row for row in rows if row["status"] == "done"])


@pytest.mark.parametrize("owner", OWNERS)
def test_twenty_monitors_whose_first_close_is_refused_all_go_on(tmp_path, monkeypatch, owner):
    case = reach_case(tmp_path, monkeypatch, owner)
    jobs = []
    for number in range(20):
        case.agent._current_run_params.request_id = f"reach-create-{number}"
        jobs.append(create(case, {}, name=f"监控 {number:02d}", description=f"检查第 {number} 个仓库"))
    assert len({job["job_id"] for job in jobs}) == 20
    due, finish, mark = max(float(job["next_run_at"]) for job in jobs), case.repo.finish_run, case.repo.mark_run_running
    refused, started = set(), Counter()

    def refuse_first(run_id, *args, **kwargs):
        if run_id not in refused:
            refused.add(run_id)
            raise ERRORS["busy"]
        return finish(run_id, *args, **kwargs)

    def note_start(run_id, *args, **kwargs):
        started[run_id] += 1
        return mark(run_id, *args, **kwargs)

    monkeypatch.setattr(case.repo, "finish_run", refuse_first)
    monkeypatch.setattr(case.repo, "mark_run_running", note_start)
    for number, text in enumerate((FINDING, "库存只剩 2 件")):
        case.agent.backend.generate = lambda *_args, **_kwargs: ModelResponse(text=text, backend="scheduler-test")
        begin = due + 600 * number
        # 测试里被拒绝的写入会中断这一拍，所以每拍只走完一个；真实网关里各走各的车道。
        for step in range(40):
            _tick(case, begin + step / 2, ERRORS["busy"])
        assert len(refused) == 20 * (number + 1)
        for step in (111, 112, 113):
            _tick(case, begin + step)
        rows = [_rows(case, job) for job in jobs]
        assert [[row["status"] for row in of_job] for of_job in rows] == [["done"] * (number + 1)] * 20
        # 每个监控按自己的时间表走；建 20 个监控在慢机器上可能超过一秒，不能拿最后一个的时间去比。
        assert [of_job[0]["scheduled_for"] - float(job["next_run_at"]) for job, of_job in zip(jobs, rows, strict=True)] == [600 * number] * 20
        assert case.transport.texts().count(text) == 20 and heard(case) == []
    assert len(started) == 40 and set(started.values()) == {1}
    assert case.agent.conversation_store.wakes.pending() == []


def _running(case, job):
    """领取并开工，返回唤醒和领取。"""
    service, due = case.agent.scheduler_service, float(job["next_run_at"])
    service.enqueue_ready_runs(now=due)
    (signal,) = case.agent.conversation_store.wakes.pending()
    claim = service.claim_wake(signal, now=due).claim
    case.repo.mark_run_running(claim.run_id, claim.claim_id, now=due)
    return service, signal, claim, due


def test_a_refused_park_is_made_up_and_the_round_keeps_waiting(tmp_path, monkeypatch):
    """还有后续工作的一轮：停到等待也写不进时，补写之后仍是等待，不重新领取。"""
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    job = create(case, {})
    service, signal, claim, due = _running(case, job)
    _refuse(monkeypatch, case, "park_run_waiting", ERRORS["disk"], 2)
    with pytest.raises(OSError):
        service.park_waiting(claim, response=FINDING, now=due + 5)
    late = service.claim_wake(signal, now=due + 31)
    assert (late.status, late.reason_code) == ("busy", scheduler_service.CLOSE_STILL_OWED_CODE)
    assert service.claim_wake(signal, now=due + 62).status == "stale" and not scheduler_service.close_owed(claim.run_id)
    (run,) = _active(case, job)
    assert (run["status"], run["claim_id"], run["waiting_since"]) == ("waiting", "", due + 5) and _rows(case, job) == []


@pytest.mark.parametrize("later", ["failed", "park", "release"])
def test_what_was_decided_first_is_what_gets_written(tmp_path, monkeypatch, later):
    """已经跑完的一轮只是没写进账：同一次执行后面的出错处理不能把它改成失败，也不能交还重跑。"""
    case = reach_case(tmp_path, monkeypatch, "feishu-user")
    job = create(case, {})
    service, signal, claim, due = _running(case, job)
    _refuse(monkeypatch, case, "finish_run", ERRORS["busy"], 1)
    with pytest.raises(SchedulerStoreBusyError):
        service.finish(claim, status="done", response=FINDING, now=due + 5)
    answer = {"failed": lambda: service.finish(claim, status="failed", error_code="SYNTHETIC", now=due + 6),
              "park": lambda: service.park_waiting(claim, now=due + 6), "release": lambda: service.release(claim, now=due + 6)}[later]()
    assert answer is False if later == "release" else answer["status"] == "done"
    (row,) = _rows(case, job)
    assert (row["status"], row["error_code"], row["ended_at"]) == ("done", "", due + 5) and FINDING in row["response"]
    assert service.claim_wake(signal, now=due + 40).status == "stale" and not scheduler_service.close_owed(claim.run_id)


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("ended", ["deleted", "time limit"])
def test_an_owed_close_gives_way_when_the_round_ended_otherwise(tmp_path, monkeypatch, owner, ended):
    case = reach_case(tmp_path, monkeypatch, owner)
    outcome, payload = schedule(case, "create", delivery=case.delivery, **({"policy": {"run_timeout_seconds": 300}} if ended == "time limit" else {}))
    assert outcome.ok, payload
    job, thought = case.repo.get_job(payload["job"]["job_id"]), _model(case, FINDING)
    due, refusal = float(job["next_run_at"]), _refuse(monkeypatch, case, "finish_run", ERRORS["busy"], 99)
    _tick(case, due, ERRORS["busy"])
    (run,) = _active(case, job)
    assert refusal.refused == 1 and scheduler_service.close_owed(run["run_id"])
    if ended == "deleted":
        case.repo.delete_job(job["job_id"], expected_version=None)
        refusal.left = 0
    for step in (61, 122, 361, 422, 483):
        _tick(case, due + step, ERRORS["busy"])
        future = case.agent.scheduler_service.round_supervision.future
        if future is not None:
            future.result()
    assert _active(case, job) == [] and not scheduler_service.close_owed(run["run_id"])
    assert case.agent.conversation_store.wakes.pending() == [] and len(thought) == 1
    refusal.left = 0
    _tick(case, due + 600)
    assert len(thought) == (1 if ended == "deleted" else 2)
