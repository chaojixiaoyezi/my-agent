"""单进程会话、线程历史和工作流的确定性回放。"""
from __future__ import annotations

import random
import threading
from dataclasses import replace

import pytest

from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.conversation.local_run_control import LocalRunControl
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.cli.chat_parts.control_runtime import (
    ChatControlExecution,
    ChatControlState,
    execute_chat_control,
)
from agent_py_agent.cli.chat_parts.tui_block_renderer import TuiRenderContext, render_tui_snapshot
from agent_py_agent.cli.chat_parts.tui_markdown import fragments_text
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime, TuiTurnSummary


# LLM: The agent owns only this invocation's temporary home; no model/network is run.
# 函数用途: 构造独立的真实会话和运行账本。
def _agent(root):
    return SimpleAgent(AgentConfig(my_agent_home=str(root / 'home'), model_backend='echo',
                                  gateway_per_user_owner_scoping=False), root / 'workspace')


def _assert_footer(frame, total, running):
    footer = fragments_text(frame.footer).rstrip()
    assert '/route' not in footer, 'forbidden_footer_route'
    assert not footer.lstrip().startswith(('简洁', '详细')), 'forbidden_footer_mode'
    if total == 0:
        assert '后台Agent' not in footer, 'zero_agent_badge_visible'
    else:
        assert footer.endswith(f'后台Agent：运行 {running} / 总 {total}'), 'agent_badge_not_trailing'


# LLM: The checks consume the same continuous TuiRuntime/StateStore at every checkpoint,
# and reread the actual thread index. No hand-built TuiViewSnapshot or task-id oracle.
# 函数用途: 对真实当前视图和持久会话同时验证任务隔离及多种 footer 状态。
def _headless_checkpoint(runtime, store, thread_id, *, retired_ids=()):
    thread = store.threads.require(thread_id)
    assert not set(retired_ids).intersection((*thread.task_ids, *thread.active_task_ids)), 'old_task_leaked'
    snapshot = runtime.store.snapshot()
    if retired_ids:
        visible = repr((snapshot.stable_blocks, snapshot.active_blocks,
                        snapshot.pending_steers, snapshot.queued_inputs, snapshot.status))
        assert not any(identifier in visible for identifier in retired_ids), 'old_ui_reference_leaked'
    for detailed in (False, True):
        for route in (False, True):
            for total, running in ((0, 0), (3, 0), (3, 2)):
                context = TuiRenderContext(width=160, detailed_transcript=detailed, route_enabled=route,
                    background_agent_count=total, background_agent_running_count=running)
                _assert_footer(render_tui_snapshot(snapshot, context), total, running)


# LLM: Local controls, guidance, original RuntimeDB authority, task links, thread succession
# and reset reducer are real. Streaming/worker terminal notifications are headless inputs;
# there is no provider call, physical process cleanup, real keyboard or Gateway HTTP claim.
# 函数用途: 在同一客户端连续经历流式回答、steer、stop、new及第二轮完成，检查旧任务不串轮。
def test_headless_bot_steer_stop_new_and_footer_invariants(tmp_path):
    from agent_py_agent.agent.runtime_db.managed_operation_store import (
        AuthorityContextMissing,
        ManagedOperationStore,
        ToolOperationAuthorityRequest,
    )

    agent = _agent(tmp_path)
    store, repo = agent.conversation_store, agent.subagents.runtime_db
    session_id, request_one, task_one = 'fg3-headless-session', 'fg3-turn-one', 'fg3-task-one'
    background_task, task_two = 'fg3-background-one', 'fg3-task-two'
    old = store.threads.get_or_create({'canonical_user_id': 'local-agent', 'channel': 'chat',
        'channel_user_id': 'local-agent', 'channel_conversation_id': session_id,
        'owner_id': agent.home_paths.owner_id, 'owner_home': str(agent.home_paths.owner_home_dir),
        'cwd': str(agent.root)})
    for task_id in (task_one, background_task):
        store.tasks.bind({'task_id': task_id, 'thread_id': old.thread_id, 'status': 'active', 'goal': task_id})
    record = repo.record_run_creation(owner_id=agent.home_paths.owner_id, conversation_task_id=task_one,
                                     run_id='fg3-run-one', thread_id=old.thread_id, role='main')
    control = LocalRunControl(request_one)
    binding = {'invocation_run_id': request_one, 'task_id': task_one, 'run_id': 'fg3-run-one',
               'agent_run_id': record['agent_run_id'], 'attempt_id': record['attempt_id']}
    assert control.bind_runtime_authority(binding)
    authority = ToolOperationAuthorityRequest(agent.home_paths.owner_id, 'fg3-run-one', task_one,
                                              'fg3-operation', 'run_command', record['attempt_id'])
    operations = ManagedOperationStore(repo)
    operations.require_authority(authority)
    runtime = TuiRuntime(session_id)
    history, outputs = [('old user', 'old assistant')], ['old output']
    runtime.bind_conversation_history(history, threading.Lock(), outputs)
    runtime.enqueue_prompt(request_one, '第一轮：核对事实', queued=False)
    first = runtime.begin_turn(request_one, task_progress_generation_id=task_one)
    _headless_checkpoint(runtime, store, old.thread_id)
    for chunk in ('第一段流式回答。', '第二段继续。'):
        assert first.write_model(chunk, public_stream=True)
        assert chunk in ''.join(block.text for block in runtime.store.snapshot().active_blocks)
        _headless_checkpoint(runtime, store, old.thread_id)
    active = ChatControlExecution(agent, False,
        ChatControlState(True, 0, '第一轮', 0, session_id, request_one, control))
    steer = execute_chat_control(active, parse_conversation_control('/btw 补充：先保留证据'))
    assert steer.ok and steer.request_id == request_one
    runtime.enqueue_active_turn_input('fg3-steer-one', '补充：先保留证据')
    assert len(runtime.store.snapshot().pending_steers) == 1
    _headless_checkpoint(runtime, store, old.thread_id)
    busy = execute_chat_control(active, parse_conversation_control('/new'))
    assert not busy.ok and busy.error_code == 'NEW_SESSION_BUSY'
    assert store.threads.require(old.thread_id).status == 'active'
    _headless_checkpoint(runtime, store, old.thread_id)
    assert runtime.request_interrupt()
    stopped = execute_chat_control(active, parse_conversation_control('/stop'))
    assert stopped.ok and stopped.delivery_status == 'accepted', stopped
    with pytest.raises(AuthorityContextMissing):
        operations.require_authority(authority)
    with pytest.raises(InterruptedError):
        control.bind_runtime_authority(binding)
    _headless_checkpoint(runtime, store, old.thread_id)
    # Simulate the worker's terminal notification, not a second implementation of /stop.
    runtime.complete_turn(request_one, TuiTurnSummary(ok=False, interrupted=True))
    control.finish()
    store.tasks.update_status({'task_id': task_one, 'status': 'interrupted'})
    _headless_checkpoint(runtime, store, old.thread_id)
    idle = ChatControlExecution(agent, False, ChatControlState(False, 0, '', 0, session_id))
    created = execute_chat_control(idle, parse_conversation_control('/new 第二轮'))
    assert created.ok and created.details['view_reset'] is True, created
    assert created.details['predecessor_thread_id'] == old.thread_id
    new_id = created.details['thread_id']
    assert new_id != old.thread_id
    runtime.publish_conversation_reset(new_id)
    assert history == [] and outputs == []
    assert runtime.conversation_reset_generation == 1
    assert runtime.store.snapshot().pending_steers == ()
    assert runtime.store.snapshot().queued_inputs == ()
    assert not store.threads.require(new_id).task_ids
    assert not store.messages.recent(new_id)
    retired_ids = (task_one, background_task, request_one, 'fg3-steer-one')
    _headless_checkpoint(runtime, store, new_id, retired_ids=retired_ids)
    archived = store.threads.require(old.thread_id)
    assert archived.status == 'archived'
    assert set(archived.task_ids) == {task_one, background_task}
    assert background_task in archived.active_task_ids, 'new_stopped_independent_background_task'
    assert store.tasks.load(background_task).status == 'active'
    resolved = store.threads.resolve(channel='chat', channel_conversation_id=session_id, channel_user_id='local-agent')
    assert resolved.thread_id == new_id
    # Delayed old streams cannot repaint after the conversation boundary.
    before_late = runtime.store.snapshot()
    first.write_model('LATE OLD TURN', public_stream=True)
    assert runtime.store.snapshot() == before_late, 'late_stream_changed_new_conversation'
    _headless_checkpoint(runtime, store, new_id, retired_ids=retired_ids)
    store.tasks.bind({'task_id': task_two, 'thread_id': new_id, 'status': 'active', 'goal': 'second turn'})
    runtime.enqueue_prompt('fg3-turn-two', '第二轮：重新开始', queued=False)
    second = runtime.begin_turn('fg3-turn-two', task_progress_generation_id=task_two)
    assert second is not first
    _headless_checkpoint(runtime, store, new_id, retired_ids=retired_ids)
    assert second.write_model('第二轮独立回答。', public_stream=True)
    _headless_checkpoint(runtime, store, new_id, retired_ids=retired_ids)
    runtime.complete_turn('fg3-turn-two', TuiTurnSummary(response_text='第二轮独立回答。', ok=True))
    store.tasks.update_status({'task_id': task_two, 'status': 'done'})
    _headless_checkpoint(runtime, store, new_id, retired_ids=retired_ids)
    latest = store.threads.require(new_id)
    assert latest.task_ids == (task_two,) and latest.active_task_ids == ()
    assert runtime.store.snapshot().active_blocks == ()
    assert runtime._turns == {} and runtime._retired_turns == {} and runtime._completing_turns == {}


# LLM: Deliberately break one production boundary only in isolated negative controls;
# the same positive simulation must detect each omission rather than merely hash its own plan.
# 函数用途: 证明遗漏真实退役或请求收口时，回放断言确实报错。
@pytest.mark.parametrize('text,total,running,reason', [
    ('/route', 0, 0, 'forbidden_footer_route'),
    ('简洁 · shortcuts', 0, 0, 'forbidden_footer_mode'),
    ('详细 · shortcuts', 0, 0, 'forbidden_footer_mode'),
    ('后台Agent：运行 0 / 总 0', 0, 0, 'zero_agent_badge_visible'),
    ('后台Agent：运行 2 / 总 3 · trailing junk', 3, 2, 'agent_badge_not_trailing'),
])
def test_footer_invariants_falsify_bad_frames(text, total, running, reason):
    frame = render_tui_snapshot(TuiRuntime('footer-counterexample').store.snapshot(), TuiRenderContext(width=160))
    with pytest.raises(AssertionError, match=reason):
        _assert_footer(replace(frame, footer=(('', text),)), total, running)


# LLM: Isolate a current-generation W range fault from old-generation retirement. Main's
# policy is fail-closed while current (not an invented expiry reason), then close after rollover.
# The valid W control and direct production validator prevent another refusal masking range acceptance.
# 函数用途: 在未换代时单独验证越界拒绝及零写入，再验证换代后原坏路由可收口。
def test_r8_thread_history_seeded_terminal_projection_replay(tmp_path):
    """固定随机种子的迟到bind/投影/完成序列，逐步核对确切身份和终态类别。"""
    from random import Random

    from agent_py_agent.tests.test_r8_record_ledgers import _thread

    random = Random(20261108)
    store, thread = _thread(tmp_path)
    terminals = {}
    for number in range(12):
        store.tasks.bind({'thread_id': thread.thread_id, 'task_id': f'task-{number}'})
    for _ in range(120):
        identifier = f'task-{random.randrange(12)}'
        action = random.choice(('bind', 'project', 'done', 'failed'))
        if action == 'bind':
            store.tasks.bind({'thread_id': thread.thread_id, 'task_id': identifier})
        elif action == 'project':
            store.tasks.update_thread_index(thread.thread_id, identifier, 'active', 1)
        else:
            store.tasks.update_status({'task_id': identifier, 'status': action})
            terminals[identifier] = action
        assert store.tasks.load(identifier).status == terminals.get(identifier, 'active')
        current = store.threads.require(thread.thread_id)
        assert not set(current.active_task_ids).intersection(terminals)
        assert store.tasks.contains_task(thread.thread_id, identifier)
    assert len(tuple(store.tasks.iter_task_ids(thread.thread_id))) == 12


def test_unknown_workflow_effect_retry_fixed_seed_trace():
    """固定种子穿插模式与自报幂等，实际重试入口始终保留一次执行边界。"""
    from agent_py_agent.agent.workflows.models import StepExecutionRecord
    from agent_py_agent.agent.workflows.step_retry import run_step_with_retry

    rng = random.Random(20261113)
    trace = []
    for number in range(64):
        mode = rng.choice(('tool_call', 'deterministic_script', 'script', 'hybrid', 'script_transform'))
        declared = rng.choice((False, True))
        step = StepExecutionRecord(step_id='effect', name='effect', mode=mode, status='running',
            started_at=0, ended_at=0, duration_ms=0, llm_involved=False,
            escalation_result={'effect_started': True, 'effect_outcome': 'unknown'})
        calls = []

        def execute():
            calls.append(number)
            step.status, step.error_code = 'failed', 'NETWORK_TIMEOUT'

        run_step_with_retry(engine=None, step=step, spec={'script_id': 'frozen-script', 'retry_policy': {
            'max_attempts': 3, 'idempotent': declared}}, outputs={}, definition={}, run=None,
            execute_fn=execute)
        assert calls == [number]
        trace.append(step.escalation_result['retry_suppressed_reason'])
    assert trace == ['UNCERTAIN_EFFECT_REPLAY_FORBIDDEN'] * 64


def test_workflow_review_outage_preserves_frozen_requirement_seeded(tmp_path):
    """有界确定性服务故障交错；审核服务消失不能让原冻结策略丢失。"""
    import random

    from agent_py_agent.agent.workflows.business_scope import WorkflowPolicyRefusal
    from agent_py_agent.agent.workflows.engine import WorkflowEngine
    from agent_py_agent.agent.workflows.governance import WorkflowEffectPhase
    from agent_py_agent.agent.workflows.models import WorkflowRunRecord

    rng = random.Random(2026111307)
    for index in range(32):
        engine = WorkflowEngine(tmp_path)
        run = WorkflowRunRecord(f'qa-{index}', 'qa-flow', '', 'manual', 'running', 1, 0, 0)
        declared = rng.choice((False, True))
        definition = {'descriptor': {'metadata': {'workflow_review_policy': {'steps': ['effect']}} if declared else {}}}
        engine.run_authorizer = lambda record, phase: None
        engine._authorize_run(run, 'preflight', definition=definition)
        engine.run_authorizer = None
        try:
            engine._authorize_run(run, WorkflowEffectPhase('effect'))
        except WorkflowPolicyRefusal as error:
            assert declared and error.details['effect_outcome'] == 'not_started'
        else:
            assert not declared
