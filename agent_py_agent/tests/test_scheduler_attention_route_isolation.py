"""验证坏的提醒路由不会占住同 owner 的定时处理车道。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import BackgroundMainAgentScheduler
from agent_py_agent.agent.conversation.background_delivery import flush_attention
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.conversation.store_threads import resolve_thread_successor_chain
from agent_py_agent.agent.gateway_parts.schedule_control import execute_schedule_control
from agent_py_agent.agent.scheduler.monitor_attention import NOTICE_ATTEMPTS_MAX_COUNT
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.tests.test_scheduler_control_lifecycle import local_case
from agent_py_agent.tests.test_scheduler_str3_review import (
    _attention_wakes,
    _commit_settlement,
    _prepare,
    _request_cancel,
)
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import (
    OWNERS,
    _case,
    _Delivery,
    _notices,
    _stuck_round,
    _waiting_due_round,
)


@pytest.mark.parametrize(("owner", "damage"), [
    ("tui-local-main", "corrupt"),
    ("feishu-user", "corrupt"),
    ("tui-local-main", "missing-successor"),
])
def test_bad_attention_route_settles_and_sibling_monitors_keep_running(tmp_path, owner, damage, monkeypatch):
    if damage == "missing-successor":
        agent, source, private, job, _actor, scope = local_case(tmp_path)
        agent.delivery_service = _Delivery("not_applicable")
        repo = agent.scheduler_repository
        command = parse_conversation_control("/schedule takeover " + job["alias"])
        assert execute_schedule_control(agent, command, scope).ok
        job = repo.get_job(job["job_id"])
        binding = private.channel_bindings[0]
        successor = agent.conversation_store.threads.succeed(private.thread_id, binding=binding)
    else:
        agent, repo, job = _case(tmp_path, owner)
    store = agent.conversation_store
    bad_run = _waiting_due_round(agent, repo, job)
    stuck = _request_cancel(agent, repo, job, bad_run)
    clock, current = _commit_settlement(agent, repo, job, stuck, monkeypatch)
    repo.pause_job(job["job_id"], expected_version=repo.get_job(job["job_id"])["version"])

    original = store.threads.require(job.get("source_thread_id") or job["thread_id"])
    binding = original.channel_bindings[0]
    neighbor = store.threads.get_or_create({
        "channel": binding.channel, "channel_conversation_id": "synthetic-healthy-monitor",
        "channel_user_id": binding.channel_user_id, "canonical_user_id": original.canonical_user_id,
        "owner_id": original.owner_id, "owner_home": original.owner_home,
    })
    other, _ = repo.create_job(SchedulerJobCreateRequest(
        name="合成兄弟监控", prompt="合成检查", thread_id=neighbor.thread_id, source_thread_id=neighbor.thread_id,
        creator=job["creator"], schedule=job["schedule"], now=current,
    ))
    other_run = _waiting_due_round(agent, repo, other)
    _request_cancel(agent, repo, other, other_run)
    repo.pause_job(other["job_id"], expected_version=repo.get_job(other["job_id"])["version"])
    if damage == "missing-successor":
        store.storage.thread_path(source.thread_id).unlink()
        store.storage.thread_path(successor.thread_id).unlink()
        target = job["notification_binding"]["binding"]
        with pytest.raises(ValueError, match="THREAD_SUCCESSOR_MISSING"):
            resolve_thread_successor_chain(store, private.thread_id,
                binding=[target["channel"], target["actor_id"], target["conversation_id"]])
    else:
        store.storage.thread_path(job["thread_id"]).write_text("{malformed")
        missing, error = store.threads.load_report(job["thread_id"])
        assert missing is None and error["error_type"] == "JSONDecodeError"

    worker = BackgroundMainAgentScheduler({"runtime": SimpleNamespace(agent=agent), "store": store})
    for step in range(NOTICE_ATTEMPTS_MAX_COUNT + 7):
        clock[0] += 35
        for _ in range(4):
            _prepare(agent, clock, current)
        for signal in _attention_wakes(store):
            worker.tick_thread(signal.thread_id, now=current + step * 35)

    assert repo.get_active_run(other_run["run_id"]) is None
    assert repo.effect_run(other_run["run_id"])["status"] == "unknown"
    assert len(_notices(agent, other)) == 1
    notice, = repo.get_job(job["job_id"])["attention"]["notices"]
    assert (notice["status"], notice["attempts"], notice["last_status"]) == (
        "pending", 1, "no_route",
    )
    assert notice["retry_at"] > current
    assert not _attention_wakes(store)


@pytest.mark.parametrize("owner", OWNERS)
def test_delivery_rechecks_a_route_corrupted_after_publication(tmp_path, owner, monkeypatch):
    agent, repo, job, run, _child = _stuck_round(tmp_path, owner)
    clock, current = _commit_settlement(agent, repo, job, run, monkeypatch)
    store = agent.conversation_store
    for _ in range(6):
        _prepare(agent, clock, current)
        if _attention_wakes(store):
            break
    signal, = _attention_wakes(store)
    store.storage.thread_path(job["thread_id"]).write_text("{malformed")

    assert flush_attention(agent, job["job_id"], expected_thread_id=signal.thread_id)
    notice, = repo.get_job(job["job_id"])["attention"]["notices"]
    assert (notice["status"], notice["attempts"], notice["last_status"]) == ("pending", 1, "no_route")
    assert not agent.delivery_service.sent
