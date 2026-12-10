"""工作流里原地跑固定命令：run_command 的 tool_call 步骤、ok_exit_codes 与 return_code 分支（本机 main 与飞书 owner）。

监控常用退出码当信号（例如 10 表示有变化）。步骤声明 ok_exit_codes 后按成功记录，输出带 return_code、stdout、
stderr，后续步骤用 condition 分支；对话里运行和监控按执行目标运行走同一条路径。
"""
from __future__ import annotations

import json
import shutil
import sys

import pytest

from agent_py_agent.agent.agent_core.host_turn_scope import host_turn_scope
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.assets.workflow_store import run_command_ok_exit_codes
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler.execution import _execute_target_tool
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.workflows.run_store import WorkflowRunStore

MODULE = ("import sys, pathlib\n"
          "pathlib.Path('ROUND_LOG').open('a').write(' '.join(sys.argv[1:]) + '\\n')\n"
          "print('checked', sys.argv[1:])\n"
          "print('x' * 50000 if '--loud' in sys.argv else '', end='')\n"
          "sys.exit(10 if '--changed' in sys.argv else 0)\n")

# Linux 上 local/main 的命令在 bwrap 里只看得到系统只读根（/usr、/bin…）；CI 的解释器装在 /opt/hostedtoolcache，
# 沙箱内不存在（退出码 127）。上面的模块只用标准库，Linux 上改用系统 python3。
PYTHON = (shutil.which('python3', path='/usr/bin:/bin') if sys.platform.startswith('linux') else None) or sys.executable


def _agent(tmp_path, channel):
    feishu = channel == 'feishu'
    agent = SimpleAgent(AgentConfig(model_backend='echo', my_agent_home=str(tmp_path / 'home'), enable_plugins=False,
                                    enable_tools=True, my_agent_owner_provider='feishu' if feishu else 'local',
                                    my_agent_owner_kind='user' if feishu else 'main',
                                    my_agent_owner_id='ou_cmd_steps' if feishu else 'main'), tmp_path / 'ws')
    # 与线上一致：监控的固定命令在 owner 根下的任务目录里跑。
    workdir = agent.home_paths.owner_home_dir / 'tasks' / 'job'
    (workdir / 'mod').mkdir(parents=True)
    (workdir / 'mod' / '__init__.py').write_text('', encoding='utf-8')
    (workdir / 'mod' / '__main__.py').write_text(MODULE, encoding='utf-8')
    return agent, workdir


def _flow(name, steps):
    return {'descriptor': {'id': name, 'kind': 'workflow', 'name': name, 'access_targets': [], 'data_sources': [],
                           'credential_refs': [], 'io_contract': {}}, 'steps': steps}


def _command(step_id, args, workdir, *, ok_exit_codes=None, condition=None):
    spec = {'tool_name': 'run_command',
            'arguments': {'command': f'{PYTHON} -m mod {args}', 'working_dir': str(workdir)}}
    if ok_exit_codes is not None:
        spec['ok_exit_codes'] = ok_exit_codes
    return {'step_id': step_id, 'name': step_id, 'mode': 'tool_call', 'on_error': 'fail', 'tool_spec': spec,
            **({'condition': condition} if condition is not None else {})}


def _last_run(agent, workflow_id):
    runs = [run for run in WorkflowRunStore(agent.home_paths.owner_home_dir).list_runs(limit=50)
            if run.workflow_id == workflow_id]
    return max(runs, key=lambda run: run.started_at or 0)


def _statuses(run):
    return [(step.step_id, step.status) for step in run.steps]


@pytest.mark.parametrize('tool_spec, message', [
    ({'tool_name': 'read_file', 'ok_exit_codes': [0]}, '只用于 run_command'),
    ({'tool_name': 'run_command', 'ok_exit_codes': [256]}, '0–255'),
    ({'tool_name': 'run_command', 'ok_exit_codes': [True]}, '0–255'),
    ({'tool_name': 'run_command', 'ok_exit_codes': []}, '0–255'),
    ({'tool_name': 'run_command', 'ok_exit_codes': list(range(17))}, '0–255'),
    ({'tool_name': 'run_command', 'ok_exit_codes': '10'}, '0–255'),
])
def test_ok_exit_codes_are_validated(tool_spec, message):
    with pytest.raises(ValueError, match=message):
        run_command_ok_exit_codes(tool_spec)
    assert run_command_ok_exit_codes({'tool_name': 'run_command'}) == {0}
    assert run_command_ok_exit_codes({'tool_name': ' run_command ', 'ok_exit_codes': [10]}) == {0, 10}


@pytest.mark.parametrize('channel', ['local', 'feishu'])
def test_command_step_runs_in_place_accepts_listed_exit_codes_and_branches(tmp_path, monkeypatch, channel):
    monkeypatch.setenv('MY_AGENT_HOME', str(tmp_path / 'home'))
    agent, workdir = _agent(tmp_path, channel)
    tool = agent.tools.tools['workflows']
    when = {'op': 'eq', 'ref': {'step_id': 'check', 'key': 'return_code'}}
    steps = [_command('check', '--round --changed', workdir, ok_exit_codes=[0, 10]),
             _command('report', '--report', workdir, condition={**when, 'value': 10}),
             _command('quiet', '--quiet', workdir, condition={**when, 'value': 0})]
    params = RunParams(run_id='cmd-run', request_id='cmd-request', attempt_id='cmd-attempt',
                       allowed_tools=['run_command', 'workflows'], save=False)
    with host_turn_scope(agent, '', params, reason='workflow_test', tool_rounds=1) as turn:
        bad = tool.execute({'action': 'save', 'workflow_id': 'flow_bad', 'description': '错用 ok_exit_codes',
                            'definition': _flow('flow_bad', [{'step_id': 'a', 'name': 'a', 'mode': 'tool_call',
                                'tool_spec': {'tool_name': 'read_file', 'arguments': {'path': 'x'}, 'ok_exit_codes': [0]}}])})
        saved = tool.execute({'action': 'save', 'workflow_id': 'flow_rc', 'definition': _flow('flow_rc', steps),
                              'description': '在原目录跑固定命令；退出码 10 表示有变化，再跑汇报命令。'})
        ran = tool.execute({'action': 'run', 'workflow_id': 'flow_rc'})
        plain_saved = tool.execute({'action': 'save', 'workflow_id': 'flow_plain', 'description': '没写 ok_exit_codes',
                                    'definition': _flow('flow_plain', [_command('check', '--round --changed', workdir)])})
        plain = tool.execute({'action': 'run', 'workflow_id': 'flow_plain'})
        turn.runtime_status = 'ok'
    assert not bad.ok and '只用于 run_command' in bad.output
    assert saved.ok and plain_saved.ok, (saved.output, plain_saved.output)
    run = _last_run(agent, 'flow_rc')
    assert ran.ok and run.status == 'succeeded', ran.output
    assert _statuses(run) == [('check', 'succeeded'), ('report', 'succeeded'), ('quiet', 'skipped')]
    check = run.steps[0].output_snapshot
    assert (check['return_code'], check['ok'], check['status'], check['error_code']) == (10, True, 'succeeded', '')
    assert "checked ['--round', '--changed']" in json.dumps(check['content_blocks'], ensure_ascii=False)
    receipt = run.steps[0].escalation_result['tool_receipt']
    assert (receipt['status'], receipt['effect_outcome']) == ('succeeded', 'succeeded')
    assert run.steps[1].output_snapshot['return_code'] == 0
    # 没写 ok_exit_codes 的步骤保持原行为：非零退出码就是失败。
    plain_run = _last_run(agent, 'flow_plain')
    assert not plain.ok and plain_run.status == 'failed' and plain_run.steps[0].error_code == 'COMMAND_FAILED'
    # 监控执行目标是这个工作流时（切换后的监控）走同一条路径。
    run_id = 'srun_' + 'c' * 32
    scheduled = RunParams(request_id=run_id, run_id=run_id, task_id=run_id, source='scheduler_tool',
                          root_user_prompt='monitor', write_boundary={'task_id': run_id})
    execution, _output = _execute_target_tool(agent, scheduled, {'kind': 'workflow', 'asset_id': 'flow_rc',
                                                                 'input_ref': {'inputs': {}}})
    assert execution.result.ok, execution.result.output
    assert _statuses(_last_run(agent, 'flow_rc')) == [('check', 'succeeded'), ('report', 'succeeded'), ('quiet', 'skipped')]
    assert (workdir / 'ROUND_LOG').read_text(encoding='utf-8').splitlines() == [
        '--round --changed', '--report', '--round --changed', '--round --changed', '--report']


# 智能体常在 io_contract 里声明 stdout（E2E 两个通道都出现过，运行按 WORKFLOW_OUTPUT_CONTRACT_VIOLATION 失败）：
#   run_command 步骤输出带 stdout/stderr（回执同一份，已脱敏；过长时与模型正文一样保留头尾），声明了也能通过。
@pytest.mark.parametrize('channel', ['local', 'feishu'])
def test_command_step_output_carries_stdout_for_declared_contracts(tmp_path, monkeypatch, channel):
    monkeypatch.setenv('MY_AGENT_HOME', str(tmp_path / 'home'))
    agent, workdir = _agent(tmp_path, channel)
    tool = agent.tools.tools['workflows']
    flow = _flow('flow_out', [_command('check', '--round --loud --changed', workdir, ok_exit_codes=[0, 10])])
    flow['descriptor']['io_contract'] = {'inputs': [], 'outputs': ['stdout', 'return_code'], 'nullable_outputs': [],
                                         'output_types': {}}
    params = RunParams(run_id='out-run', request_id='out-request', attempt_id='out-attempt',
                       allowed_tools=['run_command', 'workflows'], save=False)
    with host_turn_scope(agent, '', params, reason='workflow_test', tool_rounds=1) as turn:
        saved = tool.execute({'action': 'save', 'workflow_id': 'flow_out', 'definition': flow,
                              'description': '在原目录跑固定命令，输出交给监控判断。'})
        ran = tool.execute({'action': 'run', 'workflow_id': 'flow_out'})
        turn.runtime_status = 'ok'
    assert saved.ok, saved.output
    run = _last_run(agent, 'flow_out')
    assert ran.ok and run.status == 'succeeded', ran.output
    out = run.steps[0].output_snapshot
    assert (out['return_code'], out['stderr']) == (10, '')
    assert out['stdout'].startswith("checked ['--round', '--loud', '--changed']") and '中段省略' in out['stdout']
    assert len(out['stdout']) < 13_000 and out['stdout'].endswith('x' * 100)
