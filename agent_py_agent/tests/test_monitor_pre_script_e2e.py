"""监控先跑脚本端到端：真实 scripts 工具、真实宿主工具调用与监控池，只把模型轮换成记录器。"""
import json
import uuid
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.scheduler.execution import with_scheduled_work
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.tests import test_space_shared_credential_pool as P
from agent_py_agent.tests.test_pp1118_w7b_failure_investigation import _ScheduledDeps

_PROBE = (
    'import json, os, pathlib\n'
    'drawer = pathlib.Path(os.environ.get("MY_AGENT_SCRIPT_DATA_DIR") or ".")\n'
    'print(json.dumps({"n": 1, "drawer_set": bool(os.environ.get("MY_AGENT_SCRIPT_DATA_DIR"))}))\n'
)


def _save_script(space, script_id, code):
    result = P._tool(space, 'scripts', {'action': 'register', 'effects': 'read_only', 'description': '合成巡检脚本',
                                        'script_id': script_id, 'code': code,
                                        'descriptor': {'name': '合成巡检', 'access_targets': [], 'data_sources': [],
                                                       'credential_refs': [], 'io_contract': {'inputs': [], 'outputs': ['n']}}})
    assert result.ok, result.output


def _create_monitor(space, script_id, targets=()):
    result = ScheduleTool(space.agent).execute({
        'action': 'create', 'name': '合成巡检', 'description': '每 10 分钟先跑脚本，有输出才叫模型。',
        'prompt': '按脚本输出判断是否需要提醒我。', 'schedule_kind': 'every', 'every_seconds': 600,
        'pre_script': script_id, **({'credential_targets': list(targets)} if targets else {}),
        '__tool_call_id': uuid.uuid4().hex})
    assert result.ok, result.output
    return json.loads(result.output)['job']['job_id']


def _round(space, job_id, *, expect=None):
    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.conversation.host_actor import background_host_actor
    from agent_py_agent.agent.scheduler.service import SchedulerService

    agent = space.agent
    P._release(space)
    run = agent.scheduler_repository.reserve_manual_run(job_id)
    service = SchedulerService(agent.scheduler_repository, conversation_store=agent.conversation_store)
    at = run['dispatch_after'] + 1
    service.enqueue_ready_runs(now=at)
    signal = next(row for row in agent.conversation_store.wakes.pending() if row.root_task_id == run['run_id'])
    claimed = service.claim_wake(signal, now=at + 1)
    assert claimed.status == 'claimed'
    agent.conversation_store.claims.acquire({'thread_id': signal.thread_id, 'task_id': run['run_id'],
                                             'reason': 'scheduled_job_due'})
    agent._current_run_params = RunParams(run_id=run['run_id'], task_id=run['run_id'],
        task_attributes={'conversation_thread_id': signal.thread_id},
        host_channel_actor=background_host_actor(agent, signal.thread_id, run['run_id']))
    model = []
    deps = _ScheduledDeps(run_once=lambda kwargs: model.append(kwargs), terminal_task=lambda _task: False)
    scheduled = with_scheduled_work(deps, agent, service, claimed.claim, signal, now=at + 2)
    wake = {'wake_signal_id': signal.wake_signal_id, 'metadata': {'scheduler_prompt': '按脚本输出判断是否需要提醒我。'}}
    kwargs = {'thread_id': signal.thread_id, 'task_id': run['run_id'], 'reason': 'scheduled_job_due', 'wake_signal': wake}
    if expect is None:
        scheduled.run_once(kwargs)
    else:
        with pytest.raises(expect):
            scheduled.run_once(kwargs)
    return SimpleNamespace(run_id=run['run_id'], model=model, service=service, claim=claimed.claim, at=at)


@pytest.mark.parametrize('kind', ('user', 'main'))
def test_real_pre_script_output_reaches_the_model(tmp_path, kind):
    space = P._space(tmp_path, kind)
    _save_script(space, 'probe', _PROBE)
    job_id = _create_monitor(space, 'probe')
    done = _round(space, job_id)
    assert len(done.model) == 1, 'script printed output, so the model round must run'
    prompt = done.model[0]['wake_signal']['metadata']['scheduler_prompt']
    assert '[先跑脚本 probe 的结果]' in prompt and '"n": 1' in prompt, prompt
    observation = space.agent.scheduler_repository.get_active_run(done.run_id)['pre_script_observation']
    assert observation['status'] == 'output', observation


def test_stop_while_the_script_runs_never_records_done(tmp_path, monkeypatch):
    from agent_py_agent.agent.scheduler import execution

    space = P._space(tmp_path, 'user')
    _save_script(space, 'probe', _PROBE)
    job_id = _create_monitor(space, 'probe')
    tasks = space.agent.conversation_store.tasks

    def stopped(_agent, _service, claim, _kwargs):
        tasks.update_status({'task_id': claim.run_id, 'status': 'cancelled', 'expected_status': 'active'})
        return {'status': 'quiet', 'exit_code': 0, 'stdout': ''}

    monkeypatch.setattr(execution, 'observe_pre_script', stopped)
    done = _round(space, job_id, expect=InterruptedError)
    assert done.model == []
    assert tasks.load(done.run_id).status == 'cancelled'
    active = space.agent.scheduler_repository.get_active_run(done.run_id)
    assert active is not None and active.get('status') != 'done'
