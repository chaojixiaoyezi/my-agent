"""PA：脚本失败如实分类、effects 声明、结果未确认运行不卡后续轮次、显式收口（飞书普通用户与 local/main 双路径）。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_effects import classify_started_failure
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool
from agent_py_agent.agent.tooling.workflows_tool import WorkflowsTool
from agent_py_agent.agent.workflows import ScriptRunner, WorkflowEngine
from agent_py_agent.agent.workflows.models import ScriptExecutionResult

_OWNERS = ['owners/local/main', 'owners/providers/feishu/users/ou_pa_user']


@pytest.fixture(params=_OWNERS, ids=['tui', 'feishu'])
def owner_home(request, tmp_path):
    home = tmp_path / request.param
    home.mkdir(parents=True)
    return home


@pytest.mark.parametrize(('facts', 'expected'), [
    (dict(error_code='SCRIPT_EXIT_NONZERO', exit_code=1, cleanup_failed=False, network_access=False, has_sources=False,
          effects='undeclared'), ('failed', 'sandbox_no_network')),
    (dict(error_code='SCRIPT_TIMEOUT', exit_code=-9, cleanup_failed=False, network_access=False, has_sources=False,
          effects='external'), ('failed', 'sandbox_no_network')),
    (dict(error_code='SCRIPT_MISSING_OUTPUT_KEYS', exit_code=0, cleanup_failed=False, network_access=True,
          has_sources=False, effects='external'), ('failed', 'process_completed')),
    (dict(error_code='SCRIPT_EXIT_NONZERO', exit_code=2, cleanup_failed=False, network_access=True, has_sources=False,
          effects='read_only'), ('failed', 'declared_read_only')),
    (dict(error_code='SCRIPT_TIMEOUT', exit_code=None, cleanup_failed=False, network_access=True, has_sources=True,
          effects='idempotent'), ('failed', 'declared_idempotent')),
    (dict(error_code='SCRIPT_EXIT_NONZERO', exit_code=1, cleanup_failed=False, network_access=True, has_sources=False,
          effects='undeclared'), ('unknown', 'undetermined')),
    (dict(error_code='SCRIPT_TIMEOUT', exit_code=-9, cleanup_failed=False, network_access=False, has_sources=True,
          effects='external'), ('unknown', 'undetermined')),
    (dict(error_code='SCRIPT_EXIT_NONZERO', exit_code=1, cleanup_failed=True, network_access=False, has_sources=False,
          effects='read_only'), ('unknown', 'process_cleanup_unverified')),
])
def test_started_failure_classification_follows_enforcement_and_declarations(facts, expected):
    assert classify_started_failure(**facts) == expected


def _register(tool, **extra):
    return tool.execute({'action': 'register', 'script_id': 'probe', 'code': 'print("{}")\n', 'description': '探针',
                         'descriptor': {'name': '探针', 'access_targets': [], 'data_sources': [], 'credential_refs': [],
                                        'io_contract': {'inputs': [], 'outputs': []}}, **extra})


def test_agent_saves_must_declare_effects_and_host_registrations_are_undeclared(owner_home):
    tool = ScriptsTool(owner_home)
    refused = _register(tool)
    body = json.loads(refused.output)
    assert not refused.ok and body['error_code'] == 'SCRIPT_EFFECTS_REQUIRED' and body['field'] == 'effects'
    assert set(body['allowed_values']) == {'read_only', 'idempotent', 'external'}
    assert body['effect_outcome'] == 'not_started' and not (owner_home / 'scripts' / 'probe').exists()
    invalid = _register(tool, effects='undeclared')
    assert not invalid.ok and '$.effects' in invalid.output
    assert _register(tool, effects='read_only').ok
    store = ScriptStore(owner_home)
    assert store.get_script('probe')['metadata']['effects'] == 'read_only'
    code_edit = tool.execute({'action': 'update', 'script_id': 'probe', 'code': 'print("{}")\n# v2\n',
                              'description': '探针 v2'})
    assert json.loads(code_edit.output)['error_code'] == 'SCRIPT_EFFECTS_REQUIRED'
    declare_only = tool.execute({'action': 'update', 'script_id': 'probe', 'effects': 'external'})
    assert declare_only.ok, declare_only.output
    assert store.get_script('probe')['metadata']['effects'] == 'external'
    host = AssetDescriptor.from_dict({'id': 'host_made', 'kind': 'script', 'name': '宿主登记', 'access_targets': [],
                                      'data_sources': [], 'credential_refs': [], 'io_contract': {}})
    store.save_script(host, 'print("{}")\n')
    assert store.get_script('host_made')['metadata']['effects'] == 'undeclared'


class _ScriptedRunner(ScriptRunner):
    """按顺序回放预设结果；只替换进程执行，不改引擎的分类、暂停与准入逻辑。"""

    def __init__(self, owner_home, results):
        super().__init__(owner_home)
        self._results = list(results)

    def run_script(self, script_id, inputs=None, **_options):
        item = self._results.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _result(*, ok, outcome='', basis='', output=None):
    context = {} if ok else {'error_code': 'SCRIPT_TIMEOUT', 'effect_basis': basis, 'script_effects': 'undeclared'}
    result = ScriptExecutionResult('collect', ok, 0 if ok else None, 1.0, 0.0, 1.0, output or ({'value': 1} if ok else {}),
                                   '', '' if ok else 'timeout', '' if ok else 'SCRIPT_TIMEOUT', not ok, context)
    result.effect_outcome = 'confirmed' if ok else outcome
    return result


def _engine(home, results):
    folder = home / 'scripts' / 'collect'
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'script.json').write_text(json.dumps({
        'id': 'collect', 'kind': 'script', 'name': 'collect', 'owner_id': '', 'data_sources': [], 'access_targets': [],
        'io_contract': {'outputs': ['value']}, 'entrypoint': 'main.py', 'interpreter': 'python3', 'timeout_seconds': 5}))
    (folder / 'main.py').write_text('print("{}")\n')
    engine = WorkflowEngine(home)
    engine.runner = _ScriptedRunner(home, results)
    return engine


_WORKFLOW = {'descriptor': {'id': 'sync', 'kind': 'workflow', 'name': 'sync', 'owner_id': ''},
             'steps': [{'step_id': 'collect', 'name': 'collect', 'mode': 'deterministic_script', 'script_id': 'collect'}]}


def test_next_occurrence_closes_unknown_holder_and_runs_without_redo(owner_home):
    engine = _engine(owner_home, [_result(ok=False, outcome='unknown', basis='undetermined'), _result(ok=True)])
    first = engine.run_workflow(json.loads(json.dumps(_WORKFLOW)), {}, concurrency_policy='skip_if_running')
    assert first.status == 'paused_for_resume'
    assert first.steps[0].escalation_result['effect_outcome'] == 'unknown'
    second = engine.run_workflow(json.loads(json.dumps(_WORKFLOW)), {}, concurrency_policy='skip_if_running')
    assert getattr(second, 'status', None) == 'succeeded', second
    closed = engine.store.load_run(first.workflow_run_id)
    facts = closed.steps[0].escalation_result
    assert closed.status == 'failed' and facts['closure']['outcome'] == 'unknown_not_redone'
    assert facts['effect_settlement']['decision'] == 'closed_unknown'
    assert facts['effect_settlement']['original_effect_outcome'] == 'unknown'
    with pytest.raises(ValueError, match='WORKFLOW_RUN_CLOSED_BY_NEWER_RUN'):
        engine.resume_workflow_run(first.workflow_run_id)


def test_intentional_pause_still_blocks_the_next_occurrence(owner_home):
    engine = _engine(owner_home, [_result(ok=True, output={'value': 1, '_pause_for_resume': True})])
    first = engine.run_workflow(json.loads(json.dumps(_WORKFLOW)), {}, concurrency_policy='skip_if_running')
    assert first.status == 'paused_for_resume'
    second = engine.run_workflow(json.loads(json.dumps(_WORKFLOW)), {}, concurrency_policy='skip_if_running')
    assert second['status'] == 'skipped' and second['holder_phase'] == 'retained'
    assert engine.store.load_run(first.workflow_run_id).status == 'paused_for_resume'


def test_settle_run_records_decisions_and_redo_is_user_only(owner_home, monkeypatch):
    from agent_py_agent.agent.workflows.run_store import WorkflowRedoDecision
    engine = _engine(owner_home, [_result(ok=False, outcome='unknown', basis='undetermined'), _result(ok=True)])
    first = engine.run_workflow(json.loads(json.dumps(_WORKFLOW)), {}, concurrency_policy='skip_if_running')
    tool = WorkflowsTool(owner_home)
    monkeypatch.setattr(tool, '_engine', lambda: engine)
    original_dispatch = tool._dispatch
    runs = []

    def dispatch(params):
        # 只把 redo 的新运行接到本测试引擎（工作流未入库）；其余动作走原分派。
        if params.get('action') != 'run':
            return original_dispatch(params)
        runs.append(params)
        record = engine.run_workflow(json.loads(json.dumps(_WORKFLOW)), params['inputs'],
                                     concurrency_policy=params['concurrency_policy'])
        return {'workflow_run_id': record.workflow_run_id, 'status': record.status}

    monkeypatch.setattr(tool, '_dispatch', dispatch)
    denied = json.loads(tool.execute({'action': 'settle_run', 'workflow_run_id': first.workflow_run_id,
                                      'decision': 'redo'}).output)
    assert denied['error_code'] == 'WORKFLOW_SETTLE_DECISION_NOT_PERMITTED'
    assert denied['details']['allowed_decisions'] and denied['details']['next_action']
    choice = WorkflowRedoDecision.for_record(engine.store.load_run(first.workflow_run_id))
    receipt = tool._settle_run({'workflow_run_id': first.workflow_run_id, 'decision': 'redo'}, foreground_user=True,
                               redo_decision=choice)
    assert receipt['decision'] == 'redo' and receipt['redo']['workflow_run_id']
    settled = engine.store.load_run(first.workflow_run_id).steps[0].escalation_result['effect_settlement']
    assert settled['actor_kind'] == 'user' and settled['redo_run_id'] == receipt['redo']['workflow_run_id']
    again = tool._settle_run({'workflow_run_id': first.workflow_run_id, 'decision': 'redo'}, foreground_user=True,
                             redo_decision=choice)
    assert again['replayed'] is True and again['redo']['workflow_run_id'] == receipt['redo']['workflow_run_id']
    assert len(runs) == 1 and runs[0]['concurrency_policy'] == 'skip_if_running'
    other = json.loads(tool.execute({'action': 'settle_run', 'workflow_run_id': first.workflow_run_id,
                                     'decision': 'confirm_done'}).output)
    assert other['error_code'] == 'WORKFLOW_RUN_NOT_UNSETTLED'


def test_slash_settle_records_the_decision_on_the_run_and_the_monitor(owner_home):
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts.schedule_control import settle_monitor_occurrence
    from agent_py_agent.agent.gateway_parts.schedule_diagnostics import schedule_arguments

    engine = _engine(owner_home, [_result(ok=False, outcome='unknown', basis='undetermined') for _ in range(2)])
    runs = [engine.run_workflow(json.loads(json.dumps(_WORKFLOW)), {}, concurrency_policy='skip_if_running')
            for _ in range(2)]
    assert [run.status for run in runs] == ['paused_for_resume', 'paused_for_resume']
    state = {'job': {'job_id': 'job_pa01', 'alias': 'job01', 'name': '缓存同步', 'attention': {'uncertain': [
        {'scheduler_run_id': f'srun_{index}', 'workflow_run_id': run.workflow_run_id, 'at': 1000.0 + index,
         'decision': None} for index, run in enumerate(runs)]}}}

    def update(job_id, change):
        state['job'] = change(state['job'])
        return state['job']

    repo = SimpleNamespace(update_job_attention=update)
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=str(owner_home), owner_id=''))
    assert schedule_arguments('settle job01 not_done 2')[2][2:] == ['not_done', '2']
    ambiguous = settle_monitor_occurrence(agent, repo, state['job'], 'done', None)
    assert not ambiguous['ok'] and '请回复要处理的轮次序号和决定' in ambiguous['text'] and '/schedule' not in ambiguous['text']
    done = settle_monitor_occurrence(agent, repo, state['job'], 'done', 1)
    assert done['ok'] and done['decision'] == 'confirm_done', done
    settled = engine.store.load_run(runs[0].workflow_run_id).steps[0].escalation_result['effect_settlement']
    assert settled['decision'] == 'confirm_done' and settled['actor_kind'] == 'user'
    assert [item['decision'] for item in state['job']['attention']['uncertain']] == ['confirm_done', None]
    rest = settle_monitor_occurrence(agent, repo, state['job'], 'not_done', None)
    assert rest['ok'] and engine.store.load_run(runs[1].workflow_run_id).status == 'failed'
    none_left = settle_monitor_occurrence(agent, repo, state['job'], 'redo', None)
    assert none_left['error_code'] == 'SCHEDULE_NO_UNSETTLED_OCCURRENCE'


class _ModelNotConfigured(RuntimeError):
    error_code = 'MODEL_NOT_CONFIGURED'


def _no_model(*_args, **_kwargs):
    raise _ModelNotConfigured('没有可用模型')


@pytest.mark.parametrize('effects', [None, 'read_only', 'external'])
def test_model_step_failure_is_definite_unless_an_effectful_step_ran(owner_home, effects):
    from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
    from agent_py_agent.agent.tooling.tool_operation_coordinator import (
        TOOL_OPERATION_UNKNOWN,
        _operation_status_for_result,
    )
    from agent_py_agent.agent.tooling.workflows_tool import definite_run_failure_effect
    from agent_py_agent.agent.workflows.run_store import payload

    engine = _engine(owner_home, [_result(ok=True)])
    engine.analysis_handler = _no_model
    steps = [{'step_id': 'judge', 'name': 'judge', 'mode': 'llm_prompt'}]
    if effects:
        script_file = owner_home / 'scripts' / 'collect' / 'script.json'
        script_file.write_text(json.dumps({**json.loads(script_file.read_text()), 'metadata': {'effects': effects}}))
        steps.insert(0, {'step_id': 'collect', 'name': 'collect', 'mode': 'deterministic_script', 'script_id': 'collect'})
    record = engine.run_workflow(json.loads(json.dumps({**_WORKFLOW, 'steps': steps})), {},
                                 concurrency_policy='skip_if_running')
    assert record.status == 'failed' and record.steps[-1].error_code == 'MODEL_NOT_CONFIGURED'
    effect = definite_run_failure_effect(owner_home, payload(record))
    assert effect == ('' if effects == 'external' else 'failed')
    result = ToolHandlerOutcome('workflows', False, '{}', error_code='WORKFLOW_FAILED', effect_outcome=effect)
    result.handler_executed = True
    assert (_operation_status_for_result(result) == TOOL_OPERATION_UNKNOWN) is (effects == 'external')


def test_runner_crash_never_blocks_and_execution_error_pauses_are_closable(owner_home):
    from dataclasses import replace

    from agent_py_agent.agent.workflows.run_store import (
        closable_for_next_occurrence,
        close_for_next_occurrence,
        execution_receipt,
        replace_run_record,
    )

    engine = _engine(owner_home, [RuntimeError('runner crashed'), _result(ok=True)])
    first = engine.run_workflow(json.loads(json.dumps(_WORKFLOW)), {}, concurrency_policy='skip_if_running')
    second = engine.run_workflow(json.loads(json.dumps(_WORKFLOW)), {}, concurrency_policy='skip_if_running')
    assert first.status == 'failed' and getattr(second, 'status', None) == 'succeeded', second
    # 引擎内部异常收口（_pause_failed_run）：步骤无错误码、breakpoint 为 WORKFLOW_EXECUTION_FAILED、运行级回执未确认。
    crashed = replace_run_record(first, dict(status='paused_for_resume', breakpoint={'error_code': 'WORKFLOW_EXECUTION_FAILED'},
                                             steps=tuple(replace(step, status='paused_for_resume', error_code='')
                                                         for step in first.steps)))
    execution_receipt(crashed, effect_outcome='unknown')
    assert closable_for_next_occurrence(crashed)
    closed = close_for_next_occurrence(crashed, 'wf_next', now=1.0)
    facts = closed.steps[0].escalation_result
    assert closed.status == 'failed' and facts['effect_settlement']['decision'] == 'closed_unknown'
    intentional = replace_run_record(crashed, dict(breakpoint={'error_code': 'WORKFLOW_PAUSE_REQUESTED'}))
    assert not closable_for_next_occurrence(intentional)


# LLM: 停止、取消或网关退出打断的运行（WORKFLOW_PAUSED 带打断类型）不是有意等人：下一轮关闭它（保留记录、不重做）并照常运行；
#   有意暂停仍由 test_intentional_pause_still_blocks_the_next_occurrence 守住。
# 函数用途: 核对被打断的旧运行不会让此后每一轮都被跳过。
@pytest.mark.parametrize('interrupt', ['interrupted', 'cancelled'])
def test_interrupted_run_is_closed_by_the_next_occurrence_without_redo(owner_home, interrupt):
    from agent_py_agent.agent.common.cancellation import ToolCancelled

    error = InterruptedError('workflow interrupted') if interrupt == 'interrupted' else ToolCancelled('stop requested')
    engine = _engine(owner_home, [error, _result(ok=True)])
    with pytest.raises(type(error)) as caught:
        engine.run_workflow(json.loads(json.dumps(_WORKFLOW)), {}, concurrency_policy='skip_if_running')
    first = caught.value.record
    assert first.status == 'paused_for_resume' and first.breakpoint['error_code'] == 'WORKFLOW_PAUSED'
    assert first.breakpoint['error_type'] == type(error).__name__
    second = engine.run_workflow(json.loads(json.dumps(_WORKFLOW)), {}, concurrency_policy='skip_if_running')
    assert getattr(second, 'status', None) == 'succeeded', second
    closed = engine.store.load_run(first.workflow_run_id)
    assert closed.status == 'failed' and isinstance(closed.steps[0].escalation_result.get('closure'), dict)
    assert engine.runner._results == []  # 只跑了被打断的一次和新一轮的一次，没有重做
    with pytest.raises(ValueError, match='WORKFLOW_RUN_CLOSED_BY_NEWER_RUN'):
        engine.resume_workflow_run(first.workflow_run_id)


# 子进程里的真实引擎：脚本步骤在 runner 里睡眠（确定性的"慢脚本"），父进程 kill -9 它，等同网关在本轮执行中崩溃。
_CRASH_CHILD = '''
import json, sys, time
from pathlib import Path
from agent_py_agent.agent.workflows import ScriptRunner, WorkflowEngine

class _Sleeping(ScriptRunner):
    def run_script(self, script_id, inputs=None, **_options):
        Path(sys.argv[3]).write_text('in script step')  # 已过效果准入、正在执行脚本步骤
        time.sleep(120)
        raise SystemExit(3)

home = Path(sys.argv[1])
engine = WorkflowEngine(home)
engine.runner = _Sleeping(home)
engine.run_workflow(json.loads(sys.argv[2]), {}, concurrency_policy='skip_if_running',
                    **({'workflow_run_id': sys.argv[4]} if len(sys.argv) > 4 else {}))
'''


# 函数用途: 等子进程进入脚本步骤（已过效果准入，信号文件出现），且运行为 running、准入证明记的执行进程就是该子进程，返回运行编号。
def _running_holder_of(engine, child, ready, deadline_seconds=90.0):
    import time

    deadline = time.monotonic() + deadline_seconds
    root = engine.store.owner_home / 'data' / 'workflow_runs'
    while time.monotonic() < deadline:
        assert child.poll() is None, child.stderr.read().decode(errors='replace')[-2000:]
        for folder in (root.iterdir() if root.is_dir() and ready.exists() else ()):
            try:
                data = engine.store._read(folder.name, 'run.json', concurrent_publication=True)
            except (OSError, ValueError, KeyError):
                continue
            identity = (data.get('concurrency_claim') or {}).get('callback_identity') or {}
            if data.get('status') == 'running' and identity.get('pid') == child.pid:
                return folder.name
        time.sleep(0.05)
    raise AssertionError('子进程的工作流运行没有进入 running')


# LLM: RG B1：网关在工作流目标轮次中被 kill -9 后，运行永远停在 running、准入证明记着已死进程，之后每一轮都被跳过且
#   settle_run 拒绝。执行进程活着时必须照常挡住（skip_if_running、拒绝裁决、不改记录）；确证死亡（pid+出生身份）后，
#   下一轮按"被打断"关闭为 closed_unknown、不重做并释放名额，或由用户裁决收口。用真实子进程与真实 SIGKILL，不伪造 pid。
# 函数用途: 守住崩溃留下的孤儿运行不卡死后续轮次，且活运行绝不被误收口。
@pytest.mark.parametrize('close_by', ['next_occurrence', 'settle'])
def test_gateway_crash_mid_round_never_blocks_later_rounds(owner_home, close_by):
    import os
    import signal
    import subprocess
    import sys

    from agent_py_agent.agent.workflows.concurrency_policy import _identity_live

    engine = _engine(owner_home, [_result(ok=True)])
    ready = owner_home.parent / 'crash-child.ready'
    child = subprocess.Popen([sys.executable, '-c', _CRASH_CHILD, str(owner_home), json.dumps(_WORKFLOW), str(ready)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=dict(os.environ))
    try:
        orphan = _running_holder_of(engine, child, ready)
        # 执行进程还活着：下一轮照常跳过（不关闭、不改记录），裁决也拒绝。
        alive = engine.run_workflow(json.loads(json.dumps(_WORKFLOW)), {}, concurrency_policy='skip_if_running')
        assert alive['status'] == 'skipped' and alive['running_run_id'] == orphan, alive
        assert alive['holder_phase'] == 'executing'
        with pytest.raises(RuntimeError, match='WORKFLOW_SETTLE_RUN_EXECUTING'):
            engine.settle_workflow_run(orphan, 'confirm_not_done', actor={'actor_kind': 'user'})
        assert engine.store.load_run(orphan).status == 'running'
    finally:
        child.kill()  # SIGKILL：子进程没有任何收尾机会，等同网关被 kill -9 / OOM / 断电
        child.wait(timeout=60)
    assert child.returncode == -signal.SIGKILL
    proof = engine.store._read(orphan, 'run.json')['concurrency_claim']
    assert proof['callback_identity']['pid'] == child.pid and _identity_live(proof['callback_identity']) is False
    assert engine.store.load_run(orphan).status == 'running'  # 崩溃本身不会收口它
    if close_by == 'settle':
        receipt = engine.settle_workflow_run(orphan, 'confirm_not_done', actor={'actor_kind': 'user', 'channel': 'test'})
        assert receipt['decision'] == 'confirm_not_done' and receipt['settled_step_ids'] == ['collect'], receipt
    second = engine.run_workflow(json.loads(json.dumps(_WORKFLOW)), {}, concurrency_policy='skip_if_running')
    assert getattr(second, 'status', None) == 'succeeded', second  # 名额已释放，新一轮照常执行
    closed = engine.store.load_run(orphan)
    step = closed.steps[0]
    facts = step.escalation_result
    assert closed.status == 'failed' and step.status == 'failed'
    assert '网关进程已退出' in step.error_message and '结果未确认' in step.error_message  # 如实说明被崩溃打断
    if close_by == 'next_occurrence':
        assert facts['closure']['reason'] == 'superseded_by_next_occurrence'
        assert facts['closure']['superseding_run_id'] == second.workflow_run_id
        assert facts['closure']['outcome'] == 'unknown_not_redone'
        assert facts['effect_settlement']['decision'] == 'closed_unknown'
        with pytest.raises(ValueError, match='WORKFLOW_RUN_CLOSED_BY_NEWER_RUN'):
            engine.resume_workflow_run(orphan)
        # 关闭后仍等用户裁决一次（/schedule settle 或 settle_run）。
        settled = engine.settle_workflow_run(orphan, 'confirm_done', actor={'actor_kind': 'user', 'channel': 'test'})
        assert settled['settled_step_ids'] == ['collect']
    else:
        assert facts['effect_settlement']['decision'] == 'confirm_not_done'
    assert engine.runner._results == []  # 父进程只跑了新一轮一次；崩溃的那一轮没有被重做


# LLM: RG B1 的提醒侧：调度恢复把崩溃的那一轮记为 SCHEDULER_RUNNER_DIED（结果未知）。它是未确认轮次：一条提醒如实说明被网关
#   崩溃打断、结果未确认并给出会话内选择；待裁决项按本轮派生编号指向那次孤儿工作流运行，裁决落到该运行（执行进程已死）。
#   进程若在创建工作流运行前就死了，派生编号不存在：done/not_done 只记在监控上，redo 拒绝并说明如何在对话中请求新一轮。
# 函数用途: 守住崩溃轮次只提醒一次、可经 /schedule settle 收口到原工作流运行（TUI 与飞书）。
def test_crashed_round_offers_settle_once_and_settle_reaches_the_orphaned_run(owner_home):
    import os
    import subprocess
    import sys
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts.schedule_control import settle_monitor_occurrence
    from agent_py_agent.agent.scheduler.monitor_attention import (
        apply_attention,
        round_workflow_run_id,
    )

    engine = _engine(owner_home, [])
    orphan_id = round_workflow_run_id('srun_crash1')
    ready = owner_home.parent / 'crash-child.ready'
    child = subprocess.Popen([sys.executable, '-c', _CRASH_CHILD, str(owner_home), json.dumps(_WORKFLOW), str(ready),
                              orphan_id], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=dict(os.environ))
    try:
        assert _running_holder_of(engine, child, ready) == orphan_id
    finally:
        child.kill()
        child.wait(timeout=60)
    target = {'kind': 'workflow', 'asset_id': 'sync'}
    dead = {'status': 'unknown', 'trigger': 'due', 'error_code': 'SCHEDULER_RUNNER_DIED', 'execution_target': target,
            'error_message': '执行者已死亡，已开工操作的结果未知；不会自动重做。'}  # recovery.settle_dead_run 的收口
    state = {'job': {'job_id': 'job_pa01', 'alias': 'job01', 'name': '缓存同步', 'status': 'active', 'version': 3,
                     'schedule': {'kind': 'every', 'every_seconds': 120}, 'policy': {'failure_backoff_seconds': 0}}}
    state['job'] = apply_attention(state['job'], {**dead, 'run_id': 'srun_crash1', 'started_at': 970.0}, now=1000.0)
    state['job'] = apply_attention(state['job'], {**dead, 'run_id': 'srun_crash2'}, now=1120.0)  # 未建运行就死
    attention = state['job']['attention']
    assert [item['event'] for item in attention['notices']] == ['uncertain']  # 同因只提醒一次
    text = attention['notices'][0]['text']
    assert '网关进程退出' in text and '结果未确认' in text and f'（运行 {orphan_id}）' in text
    assert '请回复「已发生」「未发生」或「重做一次」' in text and '/schedule' not in text and '等人工输入' not in text
    assert [item['workflow_run_id'] for item in attention['uncertain']] == [
        orphan_id, round_workflow_run_id('srun_crash2')]
    # 轮次时间是本轮开工时刻（RG P3：曾写成恢复时发现崩溃的时刻）；没有开工时刻时才退回发现时刻。
    assert [item['at'] for item in attention['uncertain']] == [970.0, 1120.0]
    assert state['job']['status'] == 'active'

    def update(job_id, change):
        state['job'] = change(state['job'])
        return state['job']

    repo = SimpleNamespace(update_job_attention=update)
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=str(owner_home), owner_id=''))
    settled = settle_monitor_occurrence(agent, repo, state['job'], 'not_done', 1, channel='test')
    assert settled['ok'] and settled['workflow_run_id'] == orphan_id, settled
    record = engine.store.load_run(orphan_id)  # 执行进程已死：裁决被接受并落到原运行
    assert record.status == 'failed' and record.steps[0].escalation_result['effect_settlement']['decision'] == 'confirm_not_done'
    refused = settle_monitor_occurrence(agent, repo, state['job'], 'redo', 1, channel='test')
    assert refused['error_code'] == 'WORKFLOW_SETTLE_DECISION_INVALID' and '回复「补跑一次」' in refused['text'] and '/schedule' not in refused['text']
    done = settle_monitor_occurrence(agent, repo, state['job'], 'done', 1, channel='test')
    assert done['ok'] and done['workflow_run_id'] == ''
    assert [item['decision'] for item in state['job']['attention']['uncertain']] == ['confirm_not_done', 'confirm_done']
    assert not (owner_home / 'data' / 'workflow_runs' / round_workflow_run_id('srun_crash2')).exists()
