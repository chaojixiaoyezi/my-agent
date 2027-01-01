"""登记在聊天上的任务每一轮各跑各的，结果仍认准原聊天；任务记录不改，退回旧版照旧在聊天里跑。"""
from dataclasses import replace
from functools import partial

import pytest

from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.scheduler import execution_policy
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.agent.settings.capability_config import CapabilityConfig
from agent_py_agent.tests.test_im_execution_threads import create_plan, fixture_agent


@pytest.fixture(params=["tui", "feishu"])
def case(request, tmp_path, monkeypatch):
    """两个任务都登记在聊天上：终端一直这样登记，飞书只有很早以前的任务才这样。"""
    agent, source = fixture_agent(tmp_path, channel=request.param)
    with monkeypatch.context() as older:
        older.setattr(execution_policy, "schedule_execution_thread", lambda _agent, thread_id, *_a, **_k: thread_id)
        jobs = [create_plan(agent, key)["job_id"] for key in ("long", "short")]
    assert {agent.scheduler_repository.get_job(job)["thread_id"] for job in jobs} == {source.thread_id}
    agent._current_run_params = None
    service = SchedulerService(agent.scheduler_repository, conversation_store=agent.conversation_store,
                               own_thread_provider=partial(execution_policy.own_round_thread, agent))
    return agent, source, jobs, service


def _address(chat):
    row = chat.channel_bindings[0]
    return {"channel": row.channel, "conversation_id": row.channel_conversation_id, "actor_id": row.channel_user_id}


def _round(agent, service, job_id):
    repo = agent.scheduler_repository
    before = repo.get_job(job_id)
    run = repo.reserve_manual_run(job_id)
    service.enqueue_ready_runs(now=run["dispatch_after"] + 1)
    wake = next(row for row in agent.conversation_store.wakes.pending() if row.root_task_id == run["run_id"])
    run = repo.get_active_run(run["run_id"])
    assert run["thread_id"] == wake.thread_id
    assert all(repo.get_job(job_id)[key] == before[key] for key in ("thread_id", "source_thread_id"))
    return run, wake


def test_jobs_of_one_chat_run_apart_and_stay_registered_in_the_chat(case):
    agent, source, jobs, service = case
    older = SchedulerService(agent.scheduler_repository, conversation_store=agent.conversation_store)
    run, _wake = _round(agent, older, jobs[0])
    older._fail_without_execution(run, "SCHEDULER_TEST", now=run["dispatch_after"] + 2)
    (first, told) = zip(*(_round(agent, service, job) for job in jobs))
    assert len({run["thread_id"] for run in first} | {source.thread_id}) == 3
    # 以前在聊天里跑过的才提醒“前几轮要去查”，新布置的没有前几轮。
    assert ["先用 schedule 的 history 查" in wake.metadata["scheduler_prompt"] for wake in told] == [True, False]
    assert {run["origin_thread_id"] for run in first} == {source.thread_id}
    assert all(run["execution_context"]["origin_thread_id"] == source.thread_id for run in first)
    service._fail_without_execution(first[1], "SCHEDULER_TEST", now=first[1]["dispatch_after"] + 2)
    again, wake = _round(agent, service, jobs[1])
    assert again["thread_id"] == first[1]["thread_id"] and again["run_id"] != first[1]["run_id"]
    assert "schedule 的 history" not in wake.metadata["scheduler_prompt"]


def test_a_round_already_handed_out_stays_where_it_is(case):
    agent, source, jobs, service = case
    older = SchedulerService(agent.scheduler_repository, conversation_store=agent.conversation_store)
    run, _wake = _round(agent, older, jobs[0])
    service.enqueue_ready_runs(now=run["dispatch_after"] + 5)
    assert agent.scheduler_repository.get_active_run(run["run_id"])["thread_id"] == source.thread_id


@pytest.mark.parametrize("why", ["switched_off", "cannot"])
def test_the_job_runs_in_the_chat_when_it_cannot_move(case, monkeypatch, why):
    agent, source, jobs, service = case
    if why == "switched_off":
        monkeypatch.setattr(execution_policy, "capability_config_for_agent",
                            lambda _agent: CapabilityConfig(im_scheduled_tasks_background=False))
    else:
        def refuse(*_args, **_kwargs):
            raise DataCorruptionError("后台执行会话身份冲突")

        monkeypatch.setattr(execution_policy, "ensure_execution_thread", refuse)
    assert _round(agent, service, jobs[0])[0]["thread_id"] == source.thread_id


def test_a_job_made_inside_another_jobs_round_is_registered_in_the_chat(tmp_path):
    """任务自己的会话里再布置一个任务：不能挤进第一个任务的会话，两个互相挡。"""
    agent, source = fixture_agent(tmp_path, channel="tui")
    first = create_plan(agent, "first")["job_id"]
    own, _new = execution_policy.own_round_thread(agent, source, first, binding=_address(source))
    agent._current_run_params = replace(agent._current_run_params, task_attributes={
        **agent._current_run_params.task_attributes, "conversation_thread_id": own})
    second = agent.scheduler_repository.get_job(create_plan(agent, "second")["job_id"])
    assert (second["thread_id"], second["source_thread_id"]) == (source.thread_id, source.thread_id)
