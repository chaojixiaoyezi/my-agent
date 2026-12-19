"""在前台真实持有会话车道的 150 秒调度时间内，两个相邻时点各跑一次。"""
import json
import time
from copy import copy
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.backends.base import EchoBackend
from agent_py_agent.agent.capability.runtime_config_reload import capability_config_for_agent
from agent_py_agent.agent.conversation.claim_execution_binding import current_claim_execution
from agent_py_agent.agent.conversation.run_claim import detached_task_claim_scope_id
from agent_py_agent.agent.conversation.technical_continuation import yields_to_user_input
from agent_py_agent.agent.scheduler.control import pending_run_fields
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.agent.workflows import ScriptRunner
from agent_py_agent.tests.test_scheduler_pickup_lag import _background_scheduler, _foreground
from agent_py_agent.tests.test_scheduler_runtime import _Backend, _RetryDelivery
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import OWNERS, _case, _job_runs


@pytest.fixture(params=OWNERS)
def monitor(tmp_path, request, monkeypatch):
    agent, repo, seed = _case(tmp_path, request.param)
    config = copy(capability_config_for_agent(agent))
    # 飞书也固定在原聊天；另开执行线程会绕开这次要复现的冲突。
    config.im_scheduled_tasks_background = False
    agent._capability_config_runtime_snapshot = SimpleNamespace(config=config)
    agent.delivery_service = _RetryDelivery()
    agent.delivery_service.status = "sent" if request.param == "feishu-user" else "not_applicable"
    agent.backend = EchoBackend()
    model = _Backend()
    yields = []

    def generate(prompt, **kwargs):
        yields.append(yields_to_user_input(agent, agent._current_run_params))
        return model.generate(prompt, **kwargs)

    agent.backend.generate = generate
    scheduler = _background_scheduler(agent)
    starts = []
    original = ScriptRunner.run_script

    def observe(self, script_id, *args, **kwargs):
        claim = current_claim_execution()
        starts.append((time.time(), claim.claim_scope_id))
        return original(self, script_id, *args, **kwargs)

    monkeypatch.setattr(ScriptRunner, "run_script", observe)
    # 只推进业务时钟，后台领取、模型入口、脚本进程和消息提交都由实际调用完成。
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    try:
        yield SimpleNamespace(agent=agent, repo=repo, tid=seed["source_thread_id"], scheduler=scheduler,
                              clock=clock, starts=starts, model=model, yields=yields)
    finally:
        scheduler.close_gateway_ready_planning()
        agent.scheduler_service.monitor_pool.shutdown()


def _create(case, *, output):
    code = 'count = sum(line == "ERROR" for line in ["INFO", "ERROR"])\n'
    if output:
        code += 'print("error_count", count)\n'
    ScriptStore(case.agent.home_paths.owner_home_dir).save_script(
        AssetDescriptor("count_errors", "script", "统计错误", metadata={"effects": "read_only"}), code)
    result = ScheduleTool(case.agent).execute({
        "action": "create", "name": "错误巡检", "description": "每两分钟检查错误变化",
        "prompt": "按脚本输出提醒我。", "schedule_kind": "every", "every_seconds": 120,
        "anchor_at": time.time() + 10, "pre_script": "count_errors", "__tool_call_id": "create-counter",
        "delivery": {"mode": "origin"},
    })
    assert result.ok, result.output
    job = case.repo.get_job(json.loads(result.output)["job"]["job_id"])
    assert job["thread_id"] == case.tid and job["policy"]["misfire"] == "skip"
    return job


def _consume(case, job, due):
    case.clock[0] = due + 2
    now = time.time()
    case.agent.scheduler_service.enqueue_ready_runs(now=now)
    run, = _job_runs(case.repo, job["job_id"])
    assert run["scheduled_for"] == due
    reason = pending_run_fields(case.agent, run, now)["pending_reason"]
    ready = case.scheduler.ready_thread_ids(now=now)
    case.scheduler.tick_thread(case.tid, now=now)
    assert case.tid in ready and reason == "wake_pending", (ready, reason, case.starts)
    started, scope = case.starts[-1]
    assert 0 <= started - due <= 5
    assert scope == detached_task_claim_scope_id(case.tid, run["run_id"])
    assert case.repo.get_active_run(run["run_id"]) is None
    return run["run_id"]


@pytest.mark.parametrize("output", [False, True], ids=["quiet", "notice"])
def test_two_slots_during_user_turn(monitor, output):
    case = monitor
    store = case.agent.conversation_store
    job = _create(case, output=output)
    first = job["next_run_at"]
    ids = []
    with _foreground(store, case.tid) as holder:
        store.messages.append({"thread_id": case.tid, "role": "user", "content": "前台问题"})
        for index, due in enumerate((first, first + 120), 1):
            ids.append(_consume(case, job, due))
            assert store.claims.load(case.tid)["claim_id"] == holder["claim_id"]
            notices = [r for r in store.messages.recent(case.tid) if r.content == "已按计划完成。"]
            assert len(notices) == (index if output else 0)
            if output:
                assert 0 <= notices[-1].created_at - due < 30
                assert "error_count 1" in case.model.prompts[-1]
        case.clock[0] = first + 150
        store.messages.append({"thread_id": case.tid, "role": "assistant", "content": "前台答复"})
    assert store.claims.finish({"thread_id": case.tid, "claim_id": holder["claim_id"], "status": "finished"})
    rows, errors = case.repo.history(job_id=job["job_id"])
    assert not errors and len(rows) == len(case.starts) == 2
    assert sorted((r["scheduled_for"], r["run_id"], r["status"]) for r in rows) == [
        (first, ids[0], "done"), (first + 120, ids[1], "done")]
    assert case.repo.get_job(job["job_id"])["next_run_at"] == first + 240
    assert case.yields == ([False, False] if output else [])
    transcript = store.messages.recent(case.tid)
    # 每次模型回复保留一条内部执行结果和一条原线程通知，两者均归属本轮。
    assert [(r.role, r.content, r.metadata.get("task_id")) for r in transcript] == [
        ("user", "前台问题", None),
        *(("assistant", text, rid) for rid in ids if output for text in ("", "已按计划完成。")),
        ("assistant", "前台答复", None),
    ]
    assert [r.metadata["task_id"] for r in transcript if "internal_execution_result" in r.metadata] == (
        ids if output else [])
    if case.agent.home_paths.owner_provider == "feishu":
        assert len(case.agent.delivery_service.attempts) == (2 if output else 0)


def test_run_now_inside_creating_turn(monitor):
    case = monitor
    store = case.agent.conversation_store
    with _foreground(store, case.tid) as holder:
        job = _create(case, output=False)
        result = ScheduleTool(case.agent).execute({"action": "run_now", "job_id": job["job_id"]})
        assert result.ok, result.output
        run_id = _consume(case, job, time.time())
        assert store.claims.load(case.tid)["claim_id"] == holder["claim_id"]
        rows, errors = case.repo.history(job_id=job["job_id"])
        assert not errors and [(r["run_id"], r["trigger"], r["delivery_reason"]) for r in rows] == [
            (run_id, "manual", "pre_script_quiet")]
        assert len(case.starts) == 1 and not case.model.prompts
    assert store.claims.finish({"thread_id": case.tid, "claim_id": holder["claim_id"], "status": "finished"})
