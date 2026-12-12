"""用真实调度、卡片和子进程核对监控绑定，只有发卡运输和目标服务使用替身。"""
import hashlib
import json
import uuid

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.tests import test_space_shared_credential_pool as pool
from agent_py_agent.tests.test_monitor_pre_script_e2e import _round, _save_script


def _tui(space):
    pool._release(space)
    agent = space.agent
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        'channel': 'tui', 'channel_conversation_id': 'local-chat', 'channel_user_id': 'local-agent',
        'canonical_user_id': 'local-agent', 'owner_id': agent.home_paths.owner_id,
        'owner_home': str(agent.home_paths.owner_home_dir)})
    root = 'gwreq-' + uuid.uuid4().hex
    store.tasks.bind({'thread_id': thread.thread_id, 'task_id': root, 'goal': '巡检', 'status': 'active'})
    store.claims.acquire({'thread_id': thread.thread_id, 'task_id': root, 'reason': 'thread_goal_continue'})
    agent._current_run_params = RunParams(request_id=root, run_id=root, task_id=root,
                                         task_attributes={'conversation_thread_id': thread.thread_id})


def _monitor(space, mode='isolated'):
    result = ScheduleTool(space.agent).execute({
        'action': 'create', 'name': '巡检', 'prompt': '检查结果', 'description': '定期检查服务',
        'schedule_kind': 'every', 'every_seconds': 600, 'execution': {'mode': mode},
        'pre_script': 'probe', 'credential_targets': [pool.LOG_ALIAS], '__tool_call_id': uuid.uuid4().hex})
    assert result.ok, result.error_code
    return json.loads(result.output)['job']['job_id']


@pytest.mark.parametrize('kind', ['main', 'user'])
@pytest.mark.parametrize('mode', ['isolated', 'followup'])
def test_bound_card_reaches_service(tmp_path, kind, mode):
    space = pool._space(tmp_path, kind)
    expected = pool._secret(kind, 'monitor')
    pool._submit(space, pool.PORTAL, secret=expected, alias=pool.LOG_ALIAS)
    if kind == 'main':
        _tui(space)
    # 飞书沙箱不允许访问回环端口，HTTP 服务在子进程内用 WSGI 请求环境核对认证头。
    digest = hashlib.sha256(pool._bearer(expected).encode()).hexdigest()
    _save_script(space, 'probe', f'''
import hashlib, json, os
from wsgiref.util import setup_testing_defaults

def service(environ, start_response):
    supplied = hashlib.sha256(environ["HTTP_AUTHORIZATION"].encode()).hexdigest()
    start_response("200 OK" if supplied == "{digest}" else "403 Forbidden", [])
    return [b""]

env = {{}}
setup_testing_defaults(env)
with open(os.environ["MY_AGENT_CREDENTIAL_FILE"]) as source:
    env["HTTP_AUTHORIZATION"] = "Bearer " + json.load(source)["values"]["secret"]
service(env, lambda status, headers: print("http", status))
''')
    job_id = _monitor(space, mode)
    repo = space.agent.scheduler_repository
    job = repo.get_job(job_id)
    if kind == 'main' and mode == 'followup':
        # 同名显式改绑也必须推进定义代次，并把新卡交给下一轮。
        ref = pool._submit(space, pool.PORTAL, secret=expected, alias=pool.LOG_ALIAS)
        update = ScheduleTool(space.agent).execute({
            'action': 'update', 'job_id': job_id, 'credential_targets': [pool.LOG_ALIAS]})
        assert update.ok, update.error_code
        updated = repo.get_job(job_id)
        assert updated['definition_generation'] == job['definition_generation'] + 1
        assert updated['credential_bindings'][pool.LOG_ALIAS]['credential_ref'] == ref
        job = updated
    assert (job['creator'] == {'local': True}) == (kind == 'main')
    reserved, = repo.reserve_due_runs(now=job['next_run_at'])
    done = _round(space, job_id, reserved=reserved)
    run = repo.get_active_run(done.run_id)
    assert (run['thread_id'] != job['thread_id']) == (mode == 'isolated')
    observation = run['pre_script_observation']
    assert observation['started'] is True, observation['error_message']
    assert observation['stdout'].strip() == 'http 200 OK', observation['error_code']
    assert 'http 200' in done.model[0]['wake_signal']['metadata']['scheduler_prompt']
    pool._no_secret(space, observation, done.model[0]['wake_signal'])
    if mode == 'isolated' and kind == 'main':
        # 同一后台轮次中模型自行调用 scripts 仍然需要当前会话的发起人。
        result = pool._tool(space, 'scripts', {'action': 'run', 'script_id': 'probe', 'credentials': [pool.LOG_ALIAS]})
        assert not result.ok and result.error_code == 'CREDENTIAL_NOT_AUTHORIZED'
        assert result.metadata['handler_details']['started'] is False


@pytest.mark.parametrize(('case', 'reason'), [
    ('revoked', '已撤销'), ('expired', '已过期'), ('rotated', '已替换'),
    ('foreign', '不属于'), ('generation', '代次'), ('unbound', '未绑定'),
])
def test_invalid_card_never_starts(tmp_path, case, reason):
    from agent_py_agent.agent.common.json_io import write_json_file_atomic

    space = pool._space(tmp_path, 'user')
    agent = space.agent
    repo = agent.scheduler_repository
    _save_script(space, 'probe', 'print("launched")')
    if case != 'unbound':
        ref = pool._submit(space, pool.PORTAL, secret=pool._secret('user', 'original'), alias=pool.LOG_ALIAS)
    job_id = _monitor(space)
    if case == 'revoked':
        assert pool._tool(space, 'request_credentials', {'operation': 'revoke', 'credential_ref': ref}).ok
    elif case == 'expired':
        row = pool._row(space, ref)
        row['ready_expires_at'] = 1.0
        write_json_file_atomic(pool.credential_path(agent.home_paths.owner_home_dir, ref), row)
    elif case in ('rotated', 'unbound'):
        pool._submit(space, pool.PORTAL, secret=pool._secret('user', 'new'), alias=pool.LOG_ALIAS)
    else:
        with repo._mutation_scope() as (store, admission):
            binding = store['jobs'][job_id]['credential_bindings'][pool.LOG_ALIAS]
            if case == 'generation':
                binding['generation'] += 1
            else:
                binding['owner']['id'] = 'ou_other'
            repo._write_store_unlocked(store, admission)
    done = _round(space, job_id)
    observation = repo.get_active_run(done.run_id)['pre_script_observation']
    assert observation['started'] is False and observation['exit_code'] is None
    assert reason in observation['error_message']
    if case in ('expired', 'revoked'):
        assert ('已撤销' if case == 'expired' else '已过期') not in observation['error_message']
    prompt = done.model[0]['wake_signal']['metadata']['scheduler_prompt']
    assert reason in prompt and '重新绑定' in prompt and 'scripts save' not in prompt
    pool._no_secret(space, observation, prompt)
