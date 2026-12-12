"""同一次脚本尝试的启动、退出、效果及拒绝目标必须在公共回执中一致。"""
import json

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.user_space import task_credential_material
from agent_py_agent.agent.user_space.task_credentials import credential_path
from agent_py_agent.tests import test_space_shared_credential_pool as pool


@pytest.fixture(params=('user', 'main'))
def space(tmp_path, request):
    return pool._space(tmp_path, request.param)


@pytest.mark.parametrize('failure', [RuntimeError, OSError])
def test_delivery_failure_after_exit_preserves_launch_and_uncertainty(space, failure):
    requests = []

    def refuse_delivery(**request):
        requests.append(request['request_key'])
        raise failure('pending record unreadable')

    space.agent.script_delivery_handler = refuse_delivery
    envelope = {'protocol_version': 'script-output.v1', 'result': {},
                'delivery_intents': [{'request_key': 'notice', 'message': '巡检完成'}]}
    ScriptStore(space.agent.home_paths.owner_home_dir).save_script(
        AssetDescriptor('notify', 'script', '巡检'), f'print({json.dumps(envelope)!r})\n')
    outcome = pool._tool(space, 'scripts', {'action': 'run', 'script_id': 'notify'})
    assert requests == ['notice']
    # 副作用未确认时操作账会包一层防重放回执，监控从 handler_details 读取完整结果。
    body = outcome.metadata['handler_details']
    assert not outcome.ok and body['started'] is True
    assert body['launch_id'] and body['phase'] == 'finalize' and body['exit_code'] == 0
    assert body['cleanup_failed'] is False
    assert body['effect_outcome'] == outcome.effect_outcome == 'unknown'
    assert body['escalation_context']['effect_basis'] == 'delivery_unverified'
    assert '未启动' not in body['error_message']
    public = json.loads(outcome.output)
    assert public['error_code'] == 'TOOL_OPERATION_OUTCOME_UNKNOWN'
    assert public['reported_error_code'] == body['error_code'] == 'SCRIPT_RESULT_UNAVAILABLE'
    assert '已启动' in public['reported_output_preview'] and not outcome.retryable


def test_definition_read_error_is_a_complete_prestart_receipt(space, monkeypatch):
    def unreadable(self, script_id):
        raise PermissionError(13, 'definition unavailable')

    monkeypatch.setattr(ScriptStore, 'get_script', unreadable)
    outcome = pool._tool(space, 'scripts', {'action': 'run', 'script_id': 'unreadable'})
    body = json.loads(outcome.output)
    assert not outcome.ok and body['started'] is False and body['ok'] is False
    assert outcome.error_code == body['error_code'] == 'READ_FAILED'
    assert body['effect_outcome'] == outcome.effect_outcome == 'not_started'
    assert body['phase'] == 'preflight' and body['stage'] == 'definition_read'
    assert body['launch_id'] == '' and body['exit_code'] is None
    assert body['stdout'] == body['stderr'] == body['stderr_tail'] == ''
    assert 'unreadable' in body['error_message'] and 'PermissionError' in body['error_message']
    assert body['next_action']


def test_recheck_refusal_names_the_lease_that_changed(space, monkeypatch):
    pool._submit(space, pool.PORTAL, secret=pool._secret(space.kind, 'portal'))
    second = pool._submit(space, pool.LOG_PORTAL, secret=pool._secret(space.kind, 'log'), alias=pool.LOG_ALIAS)
    home = space.agent.home_paths.owner_home_dir
    ScriptStore(home).save_script(AssetDescriptor('check', 'script', '巡检'), 'print("unexpected")\n')
    read_row = task_credential_material.read_credential_row
    second_path = credential_path(home, second)
    checked = []

    def rotated(path, **kwargs):
        row = read_row(path, **kwargs)
        if path == second_path and kwargs['stage'] == 'credential_recheck':
            checked.append(True)
            return {**row, 'generation': int(row.get('generation', 1)) + 1}
        return row

    monkeypatch.setattr(task_credential_material, 'read_credential_row', rotated)
    outcome = pool._tool(space, 'scripts', {'action': 'run', 'script_id': 'check',
                                            'credentials': [pool.PORTAL, pool.LOG_ALIAS]})
    assert checked == [True]
    body = json.loads(outcome.output)
    assert not outcome.ok and body['started'] is False and body['exit_code'] is None
    assert body['effect_outcome'] == outcome.effect_outcome == 'not_started'
    assert body['error_code'] == 'CREDENTIAL_INPUT_UNAVAILABLE'
    assert body['credential_target'] == pool.LOG_ALIAS
    assert pool.LOG_ALIAS in body['error_message'] and pool.PORTAL not in body['error_message']
    assert body['credential_execution']['credential_ref'] == second
    assert body['credential_execution']['launch_id'] == body['launch_id'] != ''
    pool._no_secret(space, outcome.output, outcome.metadata)
