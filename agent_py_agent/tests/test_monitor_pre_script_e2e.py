"""监控先跑脚本端到端：真实 scripts 工具、真实宿主工具调用与监控池，只把模型轮换成记录器。"""
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.claim_execution_binding import (
    ClaimExecutionBinding,
    bind_claim_execution,
)
from agent_py_agent.agent.scheduler.execution import with_scheduled_work
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.tests import test_space_shared_credential_pool as P
from agent_py_agent.tests.test_pp1118_w7b_failure_investigation import _ScheduledDeps

_PROBE = (
    'import json, os, pathlib\n'
    'drawer = pathlib.Path(os.environ.get("MY_AGENT_SCRIPT_DATA_DIR") or ".")\n'
    'print(json.dumps({"n": 1, "drawer_set": bool(os.environ.get("MY_AGENT_SCRIPT_DATA_DIR"))}))\n'
)


def _save_script(space, script_id, code, *, effects='external'):
    result = P._tool(space, 'scripts', {'action': 'save', 'effects': effects, 'script_id': script_id, 'description': '合成巡检脚本', 'code': code})
    assert result.ok, result.output


def _create_monitor(space, script_id, targets=()):
    result = ScheduleTool(space.agent).execute({
        'action': 'create', 'name': '合成巡检', 'description': '每 10 分钟先跑脚本，有输出才叫模型。',
        'prompt': '按脚本输出判断是否需要提醒我。', 'schedule_kind': 'every', 'every_seconds': 600,
        'pre_script': script_id, **({'credential_targets': list(targets)} if targets else {}),
        '__tool_call_id': uuid.uuid4().hex})
    assert result.ok, result.output
    return json.loads(result.output)['job']['job_id']


def _round(space, job_id, *, expect=None, reserved=None):
    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.conversation.host_actor import background_host_actor
    from agent_py_agent.agent.conversation.runtime import _background_claim_scope_id
    from agent_py_agent.agent.scheduler.service import SchedulerService

    agent = space.agent
    P._release(space)
    run = reserved or agent.scheduler_repository.reserve_manual_run(job_id)
    service = SchedulerService(agent.scheduler_repository, conversation_store=agent.conversation_store)
    at = run['dispatch_after'] + 1
    service.enqueue_ready_runs(now=at)
    signal = next(row for row in agent.conversation_store.wakes.pending() if row.root_task_id == run['run_id'])
    claimed = service.claim_wake(signal, now=at + 1)
    assert claimed.status == 'claimed'
    # 与后台领取和执行身份发布使用同一条已绑定车道，不能把独立任务的租约写在前台。
    scope = _background_claim_scope_id(agent.conversation_store, signal.thread_id, run['run_id'])
    lease = agent.conversation_store.claims.acquire({'thread_id': signal.thread_id, 'task_id': run['run_id'],
                                                     'reason': 'scheduled_job_due', 'claim_scope_id': scope})
    assert lease and lease['task_id'] == run['run_id']
    agent._current_run_params = RunParams(run_id=run['run_id'], task_id=run['run_id'],
        task_attributes={'conversation_thread_id': signal.thread_id},
        host_channel_actor=background_host_actor(agent, signal.thread_id, run['run_id']))
    model = []

    def run_once(kwargs):
        # 模型轮的第一步与生产相同：在同一 claim 上为本任务绑定新的执行轮；先跑脚本留下的执行状态不能挡住它。
        from dataclasses import replace

        from agent_py_agent.agent.agent_core.runtime_mixin import _bind_main_agent_turn_params
        from agent_py_agent.agent.scheduler import execution

        params = replace(execution._pre_script_params(agent, service, claimed.claim, kwargs), source='background_main_agent')
        _bind_main_agent_turn_params(agent, '按脚本输出判断是否需要提醒我。', params)
        model.append(kwargs)

    deps = _ScheduledDeps(run_once=run_once, terminal_task=lambda _task: False)
    scheduled = with_scheduled_work(deps, agent, service, claimed.claim, signal, now=at + 2)
    wake = {'wake_signal_id': signal.wake_signal_id, 'metadata': {'scheduler_prompt': '按脚本输出判断是否需要提醒我。'}}
    kwargs = {'thread_id': signal.thread_id, 'task_id': run['run_id'], 'reason': 'scheduled_job_due', 'wake_signal': wake}
    # 生产的后台片在 run_with_heartbeat 里绑定原 claim；先跑脚本在监控池线程里靠它发布执行身份。
    binding = ClaimExecutionBinding(agent.conversation_store.claims, signal.thread_id, str(lease['claim_id']), scope)
    with bind_claim_execution(binding):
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


_TWO_SYSTEMS = (
    'import json, os, pathlib\n'
    'files = json.loads(os.environ.get("MY_AGENT_CREDENTIAL_FILES") or "{}")\n'
    'ok = 0\n'
    'for path in files.values():\n'
    '    with open(path, encoding="utf-8") as fh:\n'
    '        ok += bool(json.load(fh).get("values", {}).get("secret"))\n'
    'drawer = pathlib.Path(os.environ["MY_AGENT_SCRIPT_DATA_DIR"])\n'
    'seen = drawer / "seen.txt"\n'
    'if not seen.exists():\n'
    '    seen.write_text("1", encoding="utf-8")\n'
    '    print(f"new: 1 systems={ok}")\n'
)


@pytest.mark.parametrize('kind', ('user', 'main'))
def test_two_bound_systems_reach_the_unattended_script_and_the_second_round_is_quiet(tmp_path, kind):
    space = P._space(tmp_path, kind)
    P._submit(space, P.LOG_PORTAL, secret=P._secret(kind, 'log'), alias=P.LOG_ALIAS)
    P._submit(space, P.PORTAL, secret=P._secret(kind, 'portal'), alias='ops-portal')
    saved = P._tool(space, 'scripts', {'action': 'save', 'effects': 'external', 'script_id': 'two_systems',
                                       'description': '登录两个系统，有新情况才打印', 'code': _TWO_SYSTEMS})
    assert saved.ok, saved.output
    job_id = _create_monitor(space, 'two_systems', targets=(P.LOG_ALIAS, 'ops-portal'))
    first = _round(space, job_id)
    assert len(first.model) == 1
    prompt = first.model[0]['wake_signal']['metadata']['scheduler_prompt']
    assert 'new: 1 systems=2' in prompt, prompt
    for secret in space.secrets:
        assert secret not in prompt
    P._finish_run(space, first)
    second = _round(space, job_id)
    assert second.model == [], 'nothing printed, so no model call'
    rows, errors = space.agent.scheduler_repository.history(job_id=job_id)
    assert not errors
    row = next(item for item in rows if item['run_id'] == second.run_id)
    assert row['status'] == 'done' and row.get('delivery_reason') == 'pre_script_quiet'
    assert int(row.get('model_call_count') or 0) == 0


@pytest.mark.parametrize('kind', ('user', 'main'))
@pytest.mark.parametrize('leased', (True, False))
def test_large_drawer_quiet_only_without_lease(tmp_path, kind, leased):
    space = P._space(tmp_path, kind)
    if leased:
        P._submit(space, P.PORTAL, secret=P._secret(kind, 'monitor'))
    _save_script(space, 'history', '''
import json, os
data = b'watermark'
if 'MY_AGENT_CREDENTIAL_FILE' in os.environ:
    with open(os.environ['MY_AGENT_CREDENTIAL_FILE']) as f:
        data = json.load(f)['values']['secret'].encode()
with open('history.bin', 'wb') as f:
    f.seek(8 * 1024 * 1024 + 64)
    f.write(data)
''')
    job_id = _create_monitor(space, 'history', targets=[P.PORTAL] if leased else [])
    done = _round(space, job_id)
    path = Path(space.agent.home_paths.owner_home_dir) / 'script_data' / 'history' / 'history.bin'
    with path.open('rb') as f:
        f.seek(8 * 1024 * 1024 + 64)
        persisted = f.read() == (space.secrets[0].encode() if leased else b'watermark')
    assert persisted
    repo = space.agent.scheduler_repository
    rows, errors = repo.history(job_id=job_id)
    assert not errors
    quiet = any(row['run_id'] == done.run_id and row['status'] == 'done'
                and row['delivery_reason'] == 'pre_script_quiet' and row['model_call_count'] == 0 for row in rows)
    if not leased:
        assert quiet and not done.model
        return
    assert not quiet, f'pre_script_quiet={quiet}'
    assert len(done.model) == 1
    observation = repo.get_active_run(done.run_id)['pre_script_observation']
    assert observation['status'] == 'failed' and observation['exit_code'] == 0 and not observation['stdout']
    assert observation['error_code'] == 'SCRIPT_DRAWER_SCAN_INCOMPLETE'
    prompt = done.model[0]['wake_signal']['metadata']['scheduler_prompt']
    assert all(text in prompt for text in ('SCRIPT_DRAWER_SCAN_INCOMPLETE', 'history.bin', '8388608', '未读'))
    assert not any(secret in prompt or secret in str(observation) for secret in space.secrets)


@pytest.mark.parametrize('kind', ('user', 'main'))
def test_failed_pre_script_still_reaches_the_model(tmp_path, kind):
    space = P._space(tmp_path, kind)
    _save_script(space, 'broken', 'import sys\nsys.stderr.write("login 500\\n")\nsys.exit(3)\n')
    job_id = _create_monitor(space, 'broken')
    done = _round(space, job_id)
    assert len(done.model) == 1, 'a failed script must still hand its error to the model'
    prompt = done.model[0]['wake_signal']['metadata']['scheduler_prompt']
    assert '退出码：3' in prompt and 'login 500' in prompt and '脚本出错了' in prompt, prompt
    observation = space.agent.scheduler_repository.get_active_run(done.run_id)['pre_script_observation']
    assert observation['status'] == 'failed', observation



@pytest.mark.parametrize('kind', ('user', 'main'))
def test_host_error_after_the_script_still_reaches_the_model(tmp_path, kind, monkeypatch):
    from agent_py_agent.agent.agent_core import _tool_loop_service

    space = P._space(tmp_path, kind)
    _save_script(space, 'probe', 'print("one new alert")\n')
    job_id = _create_monitor(space, 'probe')

    def broken_record(*_args, **_kwargs):
        raise RuntimeError('tool ledger disk error')

    # 脚本已跑完、宿主记账时出错：这一轮仍要交给模型排查，模型轮必须能在同一任务上开新执行轮。
    monkeypatch.setattr(_tool_loop_service, '_record_tool_call', broken_record)
    done = _round(space, job_id)
    assert len(done.model) == 1, 'a host error inside the pre-script turn must not block the model round'
    prompt = done.model[0]['wake_signal']['metadata']['scheduler_prompt']
    assert 'SCHEDULER_PRE_SCRIPT_FAILED' in prompt and 'tool ledger disk error' in prompt, prompt
    observation = space.agent.scheduler_repository.get_active_run(done.run_id)['pre_script_observation']
    assert observation['status'] == 'failed', observation


@pytest.mark.parametrize('kind', ('user', 'main'))
@pytest.mark.parametrize('bound', [True, False], ids=['rebound', 'empty'])
def test_pre_script_only_uses_targets_at_reservation(tmp_path, kind, bound):
    from agent_py_agent.agent.assets.descriptor import AssetDescriptor, CredentialBindingRef
    from agent_py_agent.agent.assets.script_store import ScriptStore
    from agent_py_agent.agent.user_space.task_credential_material import HostCredentialUse
    from agent_py_agent.agent.user_space.task_credential_verification import (
        bind_job_credential_targets,
    )

    space = P._space(tmp_path, kind)
    ref = P._submit(space, P.LOG_PORTAL, secret=P._secret(kind, 'log'), alias=P.LOG_ALIAS)
    targets = [P.LOG_ALIAS, P.PORTAL_ORIGIN] if bound else []
    if bound:
        P._submit(space, P.PORTAL, secret=P._secret(kind, 'portal'))
    # 空绑定即使遇到会自动选卡的旧定义，也不能把卡传入子进程。
    refs = () if bound else (CredentialBindingRef(credential_ref=ref, alias=P.LOG_ALIAS),)
    ScriptStore(space.agent.home_paths.owner_home_dir).save_script(
        AssetDescriptor('snapshot', 'script', '巡检', credential_refs=refs),
        'import json, os\nprint("targets=" + ",".join(json.loads(os.getenv("MY_AGENT_CREDENTIAL_FILES", "{}"))))\n')
    job_id = _create_monitor(space, 'snapshot', targets)
    repo = space.agent.scheduler_repository
    if not bound:
        # 即使旧账声称有目标也不能为新一轮授权。
        with space.agent.owner_quota.admission() as admission:
            bind_job_credential_targets(space.agent.home_paths.owner_home_dir, job_id, [P.LOG_ALIAS], admission=admission)
    reserved = repo.reserve_manual_run(job_id)
    if bound:
        result = ScheduleTool(space.agent).execute({
            'action': 'update', 'job_id': job_id, 'credential_targets': [P.PORTAL_ORIGIN]})
        assert result.ok, result.error_code
        assert repo.get_job(job_id)['definition_generation'] == reserved['definition_generation'] + 1
    done = _round(space, job_id, reserved=reserved)
    row = repo.get_active_run(done.run_id)
    observation = row['pre_script_observation']
    assert observation['status'] == 'output', observation
    assert observation['stdout'].strip() == 'targets=' + ','.join(targets)
    assert row['credential_targets'] == targets
    use = HostCredentialUse(space.agent, space.agent._current_run_params, turn_redaction=None, redaction=None)
    assert use.job_credential_targets() == targets


@pytest.mark.parametrize('kind', ('user', 'main'))
@pytest.mark.parametrize('case', ('timed', 'manual', 'write_failure'))
def test_monitor_edit_publishes_script_and_targets_together(tmp_path, monkeypatch, kind, case):
    from agent_py_agent.agent.user_space import task_credential_verification as ledger

    space = P._space(tmp_path, kind)
    agent = space.agent
    repo = agent.scheduler_repository
    home = agent.home_paths.owner_home_dir
    for suffix, portal in (('a', P.PORTAL), ('b', P.LOG_PORTAL)):
        target = f'site-{suffix}'
        P._submit(space, portal, secret=P._secret(kind, suffix), alias=target)
        _save_script(space, f'sync_{suffix}', (
            'import json, os\n'
            'targets = list(json.loads(os.getenv("MY_AGENT_CREDENTIAL_FILES", "{}")))\n'
            f'print("matched" if targets == [{target!r}] else "mismatch")\n'))
    job_id = _create_monitor(space, 'sync_a', targets=['site-a'])
    before = repo.get_job(job_id)
    reserved = []
    update = repo.update_job

    def reserve_before_tool_returns(*args, **kwargs):
        # 仓库刚释放原写锁，工具尚未返回。旧实现此时才开始写新目标。
        job = update(*args, **kwargs)
        if case == 'timed':
            reserved.extend(repo.reserve_due_runs(now=job['next_run_at']))
        elif case == 'manual':
            reserved.append(repo.reserve_manual_run(job_id))
        return job

    def fail_binding(path, *_args, **_kwargs):
        assert path == ledger._jobs_path(home)
        raise OSError('binding write denied')

    with monkeypatch.context() as hooks:
        hooks.setattr(repo, 'update_job', reserve_before_tool_returns)
        if case == 'write_failure':
            hooks.setattr(ledger, 'write_private_json_file_atomic_unlocked', fail_binding)
        result = ScheduleTool(agent).execute({
            'action': 'update', 'job_id': job_id, 'description': '每十分钟用乙系统脚本和凭据巡检。',
            'pre_script': 'sync_b', 'credential_targets': ['site-b'], '__tool_call_id': uuid.uuid4().hex})

    current = repo.get_job(job_id)
    if case == 'write_failure':
        assert not result.ok
        assert current == before
        assert result.error_code == 'CREDENTIAL_STORAGE_UNAVAILABLE'
        assert result.effect_outcome == 'not_started' and result.next_action
        reserved.append(repo.reserve_manual_run(job_id))
        expected = ('sync_a', ['site-a'], before['definition_generation'])
    else:
        assert result.ok, result.error_code
        expected = ('sync_b', ['site-b'], before['definition_generation'] + 1)
    run, = reserved
    assert (run['pre_script'], run['credential_targets'], run['definition_generation']) == expected
    assert (current['pre_script'], current['credential_targets'], current['definition_generation']) == expected
    assert ledger.job_credential_targets(home, job_id) == expected[1]
    done = _round(space, job_id, reserved=run)
    observation = repo.get_active_run(done.run_id)['pre_script_observation']
    assert observation['status'] == 'output' and observation['stdout'].strip() == 'matched'


@pytest.mark.parametrize('kind', ('user', 'main'))
@pytest.mark.parametrize('edit_kind', ('replace', 'revoke'))
def test_monitor_revert_pairs_script_with_targets_and_rejects_stale_undo(tmp_path, kind, edit_kind):
    space = P._space(tmp_path, kind)
    tool = ScheduleTool(space.agent)
    repo = space.agent.scheduler_repository
    for name in ('sync_a', 'sync_b'):
        _save_script(space, name, _PROBE)
    original = P._submit(space, P.PORTAL, secret=P._secret(kind, 'first'), alias='site-a')
    job_id = _create_monitor(space, 'sync_a', ['site-a'])
    # 撤销时同名卡已更换，必须恢复前像中的原引用，不能重新选卡。
    P._submit(space, P.PORTAL, secret=P._secret(kind, 'later'), alias='site-a')

    def execute(action, **fields):
        result = tool.execute(dict(action=action, job_id=job_id, **fields))
        assert result.ok, result.error_code
        return json.loads(result.output)['job']

    def check_pair(script, targets):
        restored = execute('revert')
        for job in (restored, execute('get'), repo.get_job(job_id)):
            assert (job['pre_script'], job['credential_targets']) == (script, targets)
        assert P._ledger(space)['job_targets'].get(job_id, []) == targets
        assert repo.get_job(job_id)['credential_bindings']['site-a']['credential_ref'] == original
        return restored

    if edit_kind == 'replace':
        execute('update', credential_targets=['site-b'])
        check_pair('sync_a', ['site-a'])
        execute('update', pre_script='sync_b', credential_targets=['site-b'], description='改用乙系统巡检。')
        check_pair('sync_a', ['site-a'])
        return
    prompt = '有新消息时汇总。'
    edit = execute('update', prompt=prompt, description='汇总新消息。')
    undo = repo.root / 'descriptions' / (job_id + '.json.undo')
    stale = undo.read_bytes()
    revoked = execute('update', credential_targets=[])
    current = undo.read_bytes()
    # 模拟只恢复了上次的旁路快照，不能拿旧版提示词的前像覆盖已撤销的目标。
    undo.write_bytes(stale)
    refused = tool.execute({'action': 'revert', 'job_id': job_id})
    assert not refused.ok and refused.error_code == 'ASSET_REVISION_CONFLICT'
    assert repo.get_job(job_id)['credential_targets'] == [] and job_id not in P._ledger(space)['job_targets']
    assert revoked['description'] == edit['description']
    assert revoked['description_revision'] == edit['description_revision'] + 1
    undo.write_bytes(current)
    assert check_pair('sync_a', ['site-a'])['prompt'] == prompt


@pytest.mark.parametrize('kind', ('user', 'main'))
def test_legacy_binding_adopted_once_and_script_change_clears_rollback_ledger(tmp_path, kind):
    from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage
    from agent_py_agent.agent.user_space import task_credential_verification as ledger

    space = P._space(tmp_path, kind)
    repo = space.agent.scheduler_repository
    for script in ('sync_a', 'sync_b'):
        _save_script(space, script, _PROBE)
    job_id = _create_monitor(space, 'sync_a', ['site-a'])
    # 12-11 只把目标写在凭据账里，调度账没有此字段。
    with repo._mutation_scope() as (store, admission):
        old = store['jobs'][job_id]
        del old['credential_targets']
        repo._write_store_unlocked(store, admission)
    page = SchedulerTickPage(float('inf'), limit=1)
    run, = repo.reserve_due_runs(now=old['next_run_at'], page=page)
    adopted = repo.get_job(job_id)
    assert run['credential_targets'] == adopted['credential_targets'] == ['site-a']
    assert adopted['definition_generation'] == old['definition_generation']
    assert repo.get_active_run(run['run_id'])['credential_targets'] == ['site-a']

    tool = ScheduleTool(space.agent)
    update = tool.execute({'action': 'update', 'job_id': job_id, 'pre_script': 'sync_b', 'description': '改用乙系统。'})
    assert update.ok, update.error_code
    result = json.loads(update.output)
    assert result['credential_targets_cleared'] and 'credential_targets' in result['next_action']
    assert repo.get_job(job_id)['credential_targets'] == []
    assert job_id not in P._ledger(space)['job_targets']
    assert repo.get_active_run(run['run_id'])['credential_targets'] == ['site-a']
    repo.cancel_job_runs(job_id, expected_version=None)
    pending = repo.reserve_manual_run(job_id)
    # 12-11 启动排队中的乙脚本时会读最新账本，此时不能提前恢复甲的授权。
    refused = tool.execute({'action': 'revert', 'job_id': job_id})
    assert not refused.ok and refused.error_code == 'SCHEDULER_CONFLICT'
    assert refused.effect_outcome == 'not_started' and refused.next_action
    assert repo.get_active_run(pending['run_id'])['credential_targets'] == []
    assert job_id not in P._ledger(space)['job_targets']
    # 已接管过的空绑定不再信任旧账，即使旧版本又写入了目标。
    with space.agent.owner_quota.admission() as admission:
        ledger.bind_job_credential_targets(space.agent.home_paths.owner_home_dir, job_id, ['site-a'], admission=admission)
    repo.cancel_job_runs(job_id, expected_version=None)
    assert repo.reserve_manual_run(job_id)['credential_targets'] == []


@pytest.mark.parametrize('kind', ('user', 'main'))
@pytest.mark.parametrize('bound', (False, True))
def test_detached_legacy_round_requires_provably_empty_binding(tmp_path, kind, bound):
    from agent_py_agent.agent.scheduler.repository import SchedulerStateError

    space = P._space(tmp_path, kind)
    repo = space.agent.scheduler_repository
    if bound:
        _save_script(space, 'sync_a', _PROBE)
    job_id = _create_monitor(space, 'sync_a' if bound else None, ['site-a'] if bound else [])
    run_id = repo.reserve_manual_run(job_id)['run_id']
    with repo._mutation_scope() as (store, admission):
        del store['jobs'][job_id]
        del store['runs'][run_id]['credential_targets']
        repo._write_store_unlocked(store, admission)

    if bound:
        with pytest.raises(SchedulerStateError) as refused:
            repo.claim_run(run_id, lease_seconds=60)
        assert refused.value.error_code == 'SCHEDULER_CONFLICT'
        assert refused.value.details['effect_outcome'] == 'not_started' and refused.value.details['next_action']
        assert repo.get_active_run(run_id)['status'] == 'queued'
        assert P._ledger(space)['job_targets'][job_id] == ['site-a']
    else:
        claim = repo.claim_run(run_id, lease_seconds=60)
        assert claim['status'] == 'claimed' and claim['credential_targets'] == []


@pytest.mark.parametrize('kind', ('user', 'main'))
def test_rollback_never_sees_other_script_grant_during_pair_switch(tmp_path, monkeypatch, kind):
    from agent_py_agent.agent.user_space import task_credential_verification as ledger

    space = P._space(tmp_path, kind)
    repo = space.agent.scheduler_repository
    home = space.agent.home_paths.owner_home_dir
    for script in ('sync_a', 'sync_b'):
        _save_script(space, script, _PROBE)
    job_id = _create_monitor(space, 'sync_b', ['site-b'])
    with repo._mutation_scope() as (store, admission):
        del store['jobs'][job_id]['credential_targets']
        repo._write_store_unlocked(store, admission)

    write = repo._write_store_unlocked
    boundary = []

    def observe_write(store, *args, **kwargs):
        if store['jobs'][job_id]['pre_script'] == 'sync_a':
            disk = json.loads(repo.store_path.read_text())['jobs'][job_id]
            boundary.append((disk['pre_script'], disk.get('credential_targets'), ledger.job_credential_targets(home, job_id)))
        return write(store, *args, **kwargs)

    monkeypatch.setattr(repo, '_write_store_unlocked', observe_write)
    tool = ScheduleTool(space.agent)
    updated = tool.execute({'action': 'update', 'job_id': job_id, 'description': '使用甲系统。',
                            'pre_script': 'sync_a', 'credential_targets': ['site-a']})
    assert updated.ok, updated.error_code
    assert boundary == [('sync_b', ['site-b'], [])]
    assert repo.get_job(job_id)['credential_targets'] == ledger.job_credential_targets(home, job_id) == ['site-a']

    # 新定义已发布，旧版副本的最后一步单独失败。不能谎报主体未提交，也不能退回甲的授权。
    bind = ledger.bind_job_credential_targets

    def fail_publish(owner, key, targets, **kwargs):
        if targets == ['site-b'] and json.loads(repo.store_path.read_text())['jobs'][key]['pre_script'] == 'sync_b':
            raise OSError('projection unavailable')
        return bind(owner, key, targets, **kwargs)

    with monkeypatch.context() as hooks:
        hooks.setattr(ledger, 'bind_job_credential_targets', fail_publish)
        failed = tool.execute({'action': 'update', 'job_id': job_id, 'description': '切回乙系统。',
                               'pre_script': 'sync_b', 'credential_targets': ['site-b']})
    assert not failed.ok and failed.error_code == 'CREDENTIAL_STORAGE_UNAVAILABLE'
    assert failed.effect_outcome == 'unknown' and not failed.retryable and failed.next_action
    assert failed.result_envelope['committed'] is True and failed.result_envelope['job_id'] == job_id
    committed = repo.get_job(job_id)
    assert (committed['pre_script'], committed['credential_targets']) == ('sync_b', ['site-b'])
    assert ledger.job_credential_targets(home, job_id) == []
    repaired = tool.execute({'action': 'update', 'job_id': job_id, 'credential_targets': ['site-b']})
    assert repaired.ok and ledger.job_credential_targets(home, job_id) == ['site-b']
