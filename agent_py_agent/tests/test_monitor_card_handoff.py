"""用真实调度、卡片和子进程核对监控绑定，只有发卡运输和目标服务使用替身。"""
import hashlib
import json
import time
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


def _legacy_monitor(space, mode='isolated', *, ledger_only=False, extra_target=None):
    repo = space.agent.scheduler_repository
    _save_script(space, 'probe', '''
import json, os
files = json.loads(os.environ["MY_AGENT_CREDENTIAL_FILES"])
for path in files.values():
    with open(path) as source:
        assert json.load(source)["values"]["secret"]
print("ready", len(files))
''')
    job_id = _monitor(space, mode)
    # 12-11 的目标在兼容账。已经接管目标的版本把它写在 job 上，两者都没有卡片快照。
    with repo._mutation_scope() as (store, admission):
        job = store['jobs'][job_id]
        job.pop('credential_bindings', None)
        if ledger_only:
            del job['credential_targets']
        if extra_target:
            job['credential_targets'].append(extra_target)
        repo._write_store_unlocked(store, admission)
    return job_id


def _legacy_creator(repo, job_id, creator, *, managed=False):
    with repo._mutation_scope() as (store, admission):
        job = store['jobs'][job_id]
        job['creator'] = creator
        if managed:
            job['creator_migration'] = {'schema_version': 'scheduler_creator_migration.v1',
                'status': 'owner_managed', 'reason_code': 'SCHEDULER_LEGACY_LOCAL_OWNER', 'at': time.time()}
        repo._write_store_unlocked(store, admission)
    assert repo.get_job(job_id)['creator'] == creator


@pytest.mark.parametrize(('kind', 'mode', 'creator'), [
    ('user', 'isolated', 'original'), ('user', 'followup', 'original'),
    ('main', 'isolated', 'original'), ('main', 'followup', 'original'),
    ('main', 'followup', None), ('main', 'isolated', None),
    ('user', 'followup', None), ('user', 'followup', {'local': True}),
])
def test_legacy_card_adopted_once(tmp_path, kind, mode, creator):
    space = pool._space(tmp_path, kind)
    ref = pool._submit(space, pool.PORTAL, secret=pool._secret(kind, 'first'), alias=pool.LOG_ALIAS)
    if kind == 'main':
        _tui(space)
    repo = space.agent.scheduler_repository
    job_id = _legacy_monitor(space, mode, ledger_only=mode == 'followup')
    if creator != 'original':
        _legacy_creator(repo, job_id, creator, managed=kind == 'main')
    reserved, = repo.reserve_due_runs(now=repo.get_job(job_id)['next_run_at'])
    before = repo.get_job(job_id)
    assert 'credential_bindings' not in before and 'credential_bindings' not in reserved
    first = _round(space, job_id, reserved=reserved)
    run = repo.get_active_run(first.run_id)
    observation = run['pre_script_observation']
    assert observation['started'] is True, observation['error_message']
    assert observation['stdout'].strip() == 'ready 1'
    job = repo.get_job(job_id)
    assert job['version'] > before['version'] and job['definition_generation'] == before['definition_generation']
    assert job['credential_bindings'] == run['credential_bindings'] == {
        pool.LOG_ALIAS: {'owner': before['owner'], 'creator': before['creator'],
                         'credential_ref': ref, 'generation': pool._row(space, ref).get('generation', 1)}}
    pool._finish_run(space, first)
    second = _round(space, job_id)
    again = repo.get_active_run(second.run_id)
    assert again['credential_bindings'] == job['credential_bindings']
    assert again['pre_script_observation']['stdout'].strip() == 'ready 1'
    pool._no_secret(space, run, again)
    if (kind, mode) == ('user', 'isolated'):
        pool._finish_run(space, second)
        pool._as(space, space.actor)
        pool._submit(space, pool.PORTAL, secret=pool._secret(kind, 'replacement'), alias=pool.LOG_ALIAS)
        rotated = _round(space, job_id)
        refusal = repo.get_active_run(rotated.run_id)['pre_script_observation']
        assert refusal['started'] is False and '已替换' in refusal['error_message']
        assert repo.get_job(job_id)['credential_bindings'] == job['credential_bindings']


@pytest.mark.parametrize(('case', 'reason'), [
    ('foreign', '不属于'), ('revoked', '已撤销'), ('expired', '已过期'), ('missing', '没有可用'),
    ('partial', '没有可用'), ('owner', '所有者不一致'), ('edit', '监控已修改'),
])
def test_legacy_card_refused_before_launch(tmp_path, monkeypatch, case, reason):
    from dataclasses import replace

    from agent_py_agent.agent.common.json_io import write_json_file_atomic
    from agent_py_agent.agent.scheduler import execution
    from agent_py_agent.agent.user_space import task_credential_groups as groups

    space = pool._space(tmp_path, 'user')
    agent = space.agent
    repo = agent.scheduler_repository
    if case != 'missing':
        ref = pool._submit(space, pool.PORTAL, secret=pool._secret('user', 'first'), alias=pool.LOG_ALIAS)
    job_id = _legacy_monitor(space, extra_target='second-site' if case == 'partial' else None)
    if case == 'revoked':
        assert pool._tool(space, 'request_credentials', {'operation': 'revoke', 'credential_ref': ref}).ok
    if case in ('expired', 'foreign'):
        row = pool._row(space, ref)
        if case == 'expired':
            row['ready_expires_at'] = 1.0
        else:
            row['owner']['owner_id'] = 'ou_other'
        write_json_file_atomic(pool.credential_path(agent.home_paths.owner_home_dir, ref), row)
    if case == 'owner':
        authority = execution._pre_script_authority

        def mismatched_claim(agent, service, claim, scope):
            owner = {**claim.run['owner'], 'id': 'ou_other'}
            return authority(agent, service, replace(claim, run={**claim.run, 'owner': owner}), scope)

        monkeypatch.setattr(execution, '_pre_script_authority', mismatched_claim)
    if case == 'edit':
        select = groups.select_space_credential
        edits = []

        def edit_after_selection(*args, **kwargs):
            result = select(*args, **kwargs)
            if not edits:
                edits.append(repo.update_job(job_id, patch={'name': '并发修改'}, expected_version=repo.get_job(job_id)['version']))
            return result

        monkeypatch.setattr(groups, 'select_space_credential', edit_after_selection)
    done = _round(space, job_id)
    if case == 'edit':
        assert done.model == [] and repo.get_active_run(done.run_id) is None
        history, errors = repo.history(job_id=job_id)
        assert not errors
        run, = history
        assert run['status'] == 'skipped' and run['delivery_reason'] == 'superseded'
        assert run['error_code'] == 'SCHEDULER_CONFLICT' and run['model_call_count'] == 0
        assert run['delivery_status'] == 'suppressed'
        assert agent.conversation_store.tasks.load(done.run_id).status == 'cancelled'
        # 终态会推进运行账，只允许这些结算字段变化，完整保留用户的并发修改。
        settled = repo.get_job(job_id)
        fields = ('version', 'updated_at', 'last_run_at', 'last_run_status', 'last_error_code')
        assert settled == {**edits[0], **{key: settled[key] for key in fields}}
    else:
        run = repo.get_active_run(done.run_id)
    observation = run['pre_script_observation']
    assert observation['started'] is False and observation['exit_code'] is None
    assert reason in observation['error_message']
    assert 'credential_bindings' not in run and 'credential_bindings' not in repo.get_job(job_id)
    if case == 'edit':
        prompt = observation['error_message']
        assert '重新绑定' not in prompt and '无需' in prompt
    else:
        prompt = done.model[0]['wake_signal']['metadata']['scheduler_prompt']
    assert reason in prompt and 'scripts save' not in prompt
    if case not in ('edit', 'owner'):
        assert ('second-site' if case == 'partial' else pool.LOG_ALIAS) in observation['error_message']
        assert '安全卡' in observation['error_message']
    pool._no_secret(space, observation, prompt)


@pytest.mark.parametrize(('kind', 'mode', 'creator', 'reason'), [
    ('main', 'followup', None, '归属'),
    ('user', 'followup', None, '本人'),
    ('user', 'isolated', {'local': True}, '本人'),
])
def test_legacy_creator_requires_verified_owner(tmp_path, monkeypatch, kind, mode, creator, reason):
    from agent_py_agent.agent.user_space import task_credentials

    space = pool._space(tmp_path, kind)
    pool._submit(space, pool.PORTAL, secret=pool._secret(kind, 'first'), alias=pool.LOG_ALIAS)
    if kind == 'main':
        _tui(space)
    repo = space.agent.scheduler_repository
    job_id = _legacy_monitor(space, mode)
    _legacy_creator(repo, job_id, creator)
    if kind == 'main':
        # 冷启动迁移若被推迟，缺标记的旧记录不能直接借用本机身份。
        from agent_py_agent.agent.scheduler import creator_migration

        monkeypatch.setattr(creator_migration, 'migrate_monitor_creators', lambda *_a, **_k: None)
    if kind == 'user' and mode == 'followup':
        monkeypatch.setattr(task_credentials, 'approval_recipient', lambda *_: ('feishu', 'ou_other'))
    done = _round(space, job_id)
    run = repo.get_active_run(done.run_id)
    observation = run['pre_script_observation']
    assert observation['started'] is False and reason in observation['error_message']
    assert 'credential_bindings' not in run and 'credential_bindings' not in repo.get_job(job_id)
    prompt = done.model[0]['wake_signal']['metadata']['scheduler_prompt']
    assert 'request_credentials' not in prompt and '重新绑定' not in prompt
    pool._no_secret(space, observation, prompt)


@pytest.mark.parametrize(('changed', 'reason'), [
    ({'claim_epoch': 2}, '认领'), ({'cancel_requested_at': 1.0}, '停止'),
    ({'pre_script_observation': {'status': 'quiet'}}, '阶段'),
])
def test_monitor_authority_lost_needs_no_card_action(changed, reason):
    from types import SimpleNamespace

    from agent_py_agent.agent.scheduler.execution import _pre_script_authority
    from agent_py_agent.agent.scheduler.pre_script import pre_script_block
    from agent_py_agent.agent.user_space.task_credential_storage import CredentialInputError

    owner = {'id': 'local/main', 'provider': 'local', 'kind': 'main'}
    run = {'owner': owner, 'status': 'running', 'claim_id': 'claim_1_abcd', 'claim_epoch': 1,
           'pre_script_observation': {'status': 'started'}}
    repo = SimpleNamespace(owner=owner, get_active_run=lambda _: {**run, **changed})
    claim = SimpleNamespace(run=run, claim_id=run['claim_id'], run_id='round')
    with pytest.raises(CredentialInputError) as caught:
        _pre_script_authority(None, SimpleNamespace(repository=repo), claim, None)
    error = caught.value
    assert error.stage == 'monitor_authority' and reason in str(error)
    block = pre_script_block('probe', {'status': 'failed', 'started': False,
        'error_code': error.code, 'error_message': str(error)})
    assert '无需' in block and '重新绑定' not in block and 'request_credentials' not in block
