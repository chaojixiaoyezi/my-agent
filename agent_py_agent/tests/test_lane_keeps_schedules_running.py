"""压缩失败或结果待核实以后，会话要停下来等用户说话；布置着定时任务的会话、没有人能说话的执行线程不能等，否则任务就停了。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
from agent_py_agent.agent.conversation.execution_threads import ensure_execution_thread
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.runtime_db.operations import RuntimeRecoveryRequiredError
from agent_py_agent.agent.scheduler.repository import SchedulerStoreBusyError
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.cli import gateway_lane_retry, gateway_loops
from agent_py_agent.tests.test_scheduler_runtime import _create_job

_ERRORS = (RuntimeRecoveryRequiredError("结果待核实"), ConversationCompactError("摘要是空的", code="COMPACT_EMPTY_SUMMARY"))


class _Case:
    """真实的定时任务账和会话库，只把后台一片换成必定失败；时钟由测试拨动。"""

    def __init__(self, tmp_path, monkeypatch, error):
        self.agent = SimpleAgent(AgentConfig(my_agent_home=str(tmp_path / "home")), tmp_path)
        self.now = 0.0
        # 只换这个模块看的钟：整个进程的钟一起换掉的话，别的后台线程会按假时间预约下次醒来，后面的用例就等不到它们。
        monkeypatch.setattr(gateway_lane_retry, "time", SimpleNamespace(monotonic=lambda: self.now))
        self.supervisor = object.__new__(gateway_loops._BackgroundThreadLaneSupervisorMixin)
        self.supervisor._lane_retry = gateway_lane_retry.BackgroundLaneRetry()

        def fail(_thread_id):
            raise error

        self.scheduler = SimpleNamespace(tick_thread=fail, store=self.agent.conversation_store,
                                         scheduler_service=SimpleNamespace(repository=self.agent.scheduler_repository))

    def thread(self, name):
        return self.agent.conversation_store.threads.get_or_create(
            {"channel": "tui", "channel_conversation_id": name, "channel_user_id": "owner"}).thread_id

    def fail(self, thread_id):
        assert self.supervisor._safe_thread_tick(self.scheduler, "base", thread_id) == []

    def ready(self, thread_id):
        return self.supervisor._lane_retry.ready(
            "base", thread_id, model_ready=lambda: True,
            inbound_marker=lambda: gateway_loops._thread_inbound_marker(self.scheduler, thread_id))


@pytest.mark.parametrize("error", _ERRORS, ids=lambda error: type(error).__name__)
@pytest.mark.parametrize("where", ["scheduled", "execution_thread", "jobs_unreadable"])
def test_a_lane_that_serves_schedules_is_tried_again_by_time(tmp_path, monkeypatch, capsys, error, where):
    case = _Case(tmp_path, monkeypatch, error)
    thread_id = case.thread("chat")
    if where == "execution_thread":
        thread_id = ensure_execution_thread(case.agent, thread_id, "job-1", kind="scheduled").thread_id
    elif where == "scheduled":
        _create_job(case.agent, thread_id, "定时核对")
    elif where == "jobs_unreadable":
        def busy(**_kwargs):
            raise SchedulerStoreBusyError("忙")

        monkeypatch.setattr(case.agent.scheduler_repository, "list_jobs", busy)

    for wait in (30, 60, 120, 240, 480, 900, 900):
        case.fail(thread_id)
        case.now += wait - 1
        assert not case.ready(thread_id)
        case.now += 1
        assert case.ready(thread_id)
    line = json.loads(capsys.readouterr().out.splitlines()[0].removeprefix("[gateway-lane-retry] "))
    assert (line["event"], line["error_code"]) == ("schedule_lane_retry", error.error_code)


@pytest.mark.parametrize("error", _ERRORS, ids=lambda error: type(error).__name__)
@pytest.mark.parametrize("job", ["none", "paused", "elsewhere"])
def test_a_plain_conversation_still_waits_for_the_user(tmp_path, monkeypatch, caplog, error, job):
    case = _Case(tmp_path, monkeypatch, error)
    thread_id = case.thread("chat")
    if job != "none":
        _create_job(case.agent, thread_id if job == "paused" else case.thread("other"), "定时核对")
    if job == "paused":
        repository = case.agent.scheduler_repository
        jobs, _ = repository.list_jobs()
        monkeypatch.setattr(repository, "list_jobs", lambda: ([{**row, "status": "paused"} for row in jobs], []))

    case.fail(thread_id)
    case.now += 100_000
    assert not case.ready(thread_id)
    assert f"error_code={error.error_code}" in caplog.text
    case.agent.conversation_store.threads.record_user_activity(thread_id, request_id="say-something")
    assert case.ready(thread_id)
