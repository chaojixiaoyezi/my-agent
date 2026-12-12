"""W2 (#03/#04/#05/#06/#07/#09) 回归单测：DAG取消与兜底跳过、并发holder_phase、未结算收口、DAG恢复与定时工具上下文。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.business_contracts import BusinessExecutionContext
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.scheduler.tool_work import execute_scheduled_tool
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.runtime_contracts import ToolResult


def _scheduler_harness(tmp_path, *, business_spaces_enabled=False, extra_tools=True):
    home = tmp_path / 'home'
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    agent = SimpleAgent(
        AgentConfig(
            my_agent_home=str(home),
            enable_tools=extra_tools,
            business_spaces_enabled=business_spaces_enabled,
            memory_path='memory.jsonl',
            orphan_supervision_interval_seconds=0,
        ),
        workspace,
    )
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        'canonical_user_id': 'user-1',
        'channel': 'chat',
        'channel_conversation_id': 'conv-w2',
        'channel_user_id': 'u-w2',
        'cwd': str(workspace),
        'now': 900,
    })
    return agent, store, thread


def _claim_due_rule(agent, store, *, now=1000):
    agent.scheduler_service.monitor_jitter_window_seconds = 0
    agent.scheduler_service.enqueue_ready_runs(now=now)
    signal = store.wakes.pending()[0]
    claim = agent.scheduler_service.claim_wake(signal, now=now).claim
    agent.scheduler_repository.mark_run_running(claim.run_id, claim.claim_id, now=now)
    kwargs = {
        'thread_id': claim.run['thread_id'],
        'task_id': claim.run_id,
        'reason': 'scheduled_run',
        'now': now,
    }
    return signal, claim, kwargs


def test_scheduled_tool_work_validates_and_propagates_business_context(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core import tool_only_execution
    from agent_py_agent.agent.gateway_parts.business_api import local_business_context

    # 1) 有效业务上下文透传至 RunParams.business_context
    agent, store, thread = _scheduler_harness(tmp_path / 'valid_ctx', business_spaces_enabled=True)
    authority, services = local_business_context(agent)
    space = services.spaces.create(
        {'name': 'w2-sched-space'},
        actor=services.actor(authority),
        idempotency_key='w2-sp-create',
    )
    valid_ctx = BusinessExecutionContext(
        owner_id=agent.home_paths.owner_id,
        space_id=space['space_id'],
        project_ref=None,
        task_id='stask_w2_tool_1',
        space_revision=space.get('revision', 0),
        binding_id=None,
        selected_method_refs=(),
        asset_version_refs=(),
        schema_version='business-execution-context.v1',
    )
    job = agent.scheduler_repository.create_job(
        SchedulerJobCreateRequest(
            name='带业务上下文的NO工具',
            prompt='',
            thread_id=thread.thread_id,
            schedule={'kind': 'every', 'every_seconds': 600, 'anchor_at': 1000, 'timezone': 'UTC'},
            rules=[
                {
                    'id': 'probe',
                    'name': '探测',
                    'use_llm': False,
                    'schedule': {'kind': 'every', 'every_seconds': 600, 'anchor_at': 1000, 'timezone': 'UTC'},
                    'tool': {'name': 'run_command', 'arguments': {'command': 'printf ok'}},
                }
            ],
            business_context=valid_ctx.to_dict(),
            now=900,
        )
    )[0]
    signal, claim, kwargs = _claim_due_rule(agent, store, now=1000)

    captured_params = []
    monkeypatch.setattr(
        tool_only_execution,
        'execute_tool_work',
        lambda _ag, params, **_kw: (
            captured_params.append(params)
            or SimpleNamespace(
                result=ToolResult(call_id='c-tool', tool_name='run_command', status='succeeded'),
                call=SimpleNamespace(call_id='c-tool'),
            ),
            '{"ok":true}',
        ),
    )
    execute_scheduled_tool(agent, agent.scheduler_service, claim, signal, kwargs)
    assert len(captured_params) == 1
    assert captured_params[0].business_context == valid_ctx

    # 2) run/job business_context 不一致触发 ScheduleValidationError -> 拒绝于未启动态
    bad_agent, bad_store, bad_thread = _scheduler_harness(tmp_path / 'invalid_ctx', business_spaces_enabled=True)
    bad_job = bad_agent.scheduler_repository.create_job(
        SchedulerJobCreateRequest(
            name='失效业务上下文拒绝',
            prompt='',
            thread_id=bad_thread.thread_id,
            schedule={'kind': 'every', 'every_seconds': 600, 'anchor_at': 1000, 'timezone': 'UTC'},
            rules=[
                {
                    'id': 'probe',
                    'name': '探测',
                    'use_llm': False,
                    'schedule': {'kind': 'every', 'every_seconds': 600, 'anchor_at': 1000, 'timezone': 'UTC'},
                    'tool': {'name': 'run_command', 'arguments': {'command': 'printf ok'}},
                }
            ],
            business_context=valid_ctx.to_dict(),
            now=900,
        )
    )[0]
    bad_signal, bad_claim, bad_kwargs = _claim_due_rule(bad_agent, bad_store, now=1000)
    tampered_ctx = {**valid_ctx.to_dict(), 'space_id': 'sp-other-tampered'}
    tampered_claim = SimpleNamespace(
        run_id=bad_claim.run_id,
        claim_id=bad_claim.claim_id,
        run={**bad_claim.run, 'business_context': tampered_ctx},
    )

    invocations = []
    monkeypatch.setattr(
        tool_only_execution,
        'execute_tool_work',
        lambda *_a, **_kw: invocations.append(1) or pytest.fail('校验失败不得执行工具'),
    )
    execute_scheduled_tool(bad_agent, bad_agent.scheduler_service, tampered_claim, bad_signal, bad_kwargs)
    assert invocations == []
    assert bad_store.tasks.load(bad_claim.run_id).status == 'abandoned'
    assert bad_store.wakes.pending_one(bad_signal.wake_signal_id) is None
    hist, _ = bad_agent.scheduler_repository.history(limit=5)
    row = next(item for item in hist if item['run_id'] == bad_claim.run_id)
    assert row['status'] == 'failed'
    assert row['error_code'] == 'SCHEDULER_BUSINESS_SOURCE_CONFLICT'
    parsed_resp = json.loads(row['response'])
    assert parsed_resp['effect_outcome'] == 'not_started'
    assert parsed_resp['next_action']
