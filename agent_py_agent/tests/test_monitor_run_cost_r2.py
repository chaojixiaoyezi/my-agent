"""合成双 owner：只复用纯准备结果，下一次启动必须看到当前定义与宿主保护。"""

import json

import pytest

from agent_py_agent.agent.assets import script_store
from agent_py_agent.agent.assets.descriptor import AssetDescriptor, execution_definition_ref
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.common.log_redaction import configured_secret_redaction
from agent_py_agent.agent.path_access_policy import host_sandbox_paths
from agent_py_agent.agent.tooling.scripts_tool import execute_fixed_script
from agent_py_agent.agent.workflows.script_runner import ScriptRunner

_SOURCE = """
import json, sys
loaded = 'agent_py_agent.agent.workflows.models' in sys.modules
from agent_py_agent.agent.workflows.runtime_sdk import (
    SCRIPT_OUTPUT_PROTOCOL_VERSION, ScriptWorkContext, emit_delivery_request, get_work_context,
)
context = get_work_context()
intent = emit_delivery_request('ready', request_key='r')
print(json.dumps(dict(count=1, eager=loaded, version=SCRIPT_OUTPUT_PROTOCOL_VERSION,
    context=isinstance(context, ScriptWorkContext), intent=intent.status)))
"""


@pytest.fixture(params=['local/main', 'providers/feishu/users/ou_synthetic_cost'])
def layout(tmp_path, request):
    app = tmp_path / 'app'
    home = app / 'owners' / request.param
    work = home / 'workspace'
    work.mkdir(parents=True)
    store = ScriptStore(home, workspace_root=work)
    store.save_script(AssetDescriptor('daily', 'script', 'synthetic-label',
                      metadata={'effects': 'read_only'}), _SOURCE)
    return app, home, work, store


def test_current_definition_and_enabled_gate_before_launch(layout):
    app, home, work, store = layout
    record = store.get_script('daily')
    pin = ('daily', record['source_scope'], execution_definition_ref(record, kind='script'))

    def launch(expected):
        runner = ScriptRunner(home, workspace_root=work, network_enabled=False, strict_sandbox=True,
                              owner_scope_root=home, agent_home_root=app,
                              host_path_protection=host_sandbox_paths(app, home))
        result, _ = execute_fixed_script(owner_home=home, script_id='daily', inputs={}, credential_targets=None,
                                        credential_use=None, timeout_seconds=15, workspace_root=work,
                                        store=store, runner=runner, scheduled_script=expected)
        return result

    first = launch(pin)
    assert first.ok and first.started
    output = json.loads(first.stdout)
    assert output['count'] == 1 and output['version'] == 'script-output.v1'
    assert output['context'] and output['intent'] == 'requested'
    # 相同目录、相同版本字段和等长入口的日常编辑，不能复用旧内容结论。
    entry = home / 'scripts' / 'daily' / 'main.py'
    entry.write_text(_SOURCE.replace('count=1', 'count=2'), encoding='utf-8')
    stale = launch(pin)
    assert not stale.started and stale.error_code == 'SCRIPT_REVISION_DRIFT'
    updated = store.get_script('daily')
    current = ('daily', updated['source_scope'], execution_definition_ref(updated, kind='script'))
    second = launch(current)
    assert second.ok and json.loads(second.stdout)['count'] == 2
    store.set_enabled('daily', False)
    disabled = launch(None)
    assert not disabled.started and disabled.error_code == 'ASSET_DISABLED_BY_OWNER'
    assert not output['eager']


def test_prepared_metadata_is_private_and_rechecks_current_scope(layout, monkeypatch):
    _, _, _, store = layout
    decodes = []
    decode = script_store._decode_script

    def observe(payload):
        decodes.append(payload['revision'])
        return decode(payload)

    monkeypatch.setattr(script_store, '_decode_script', observe)
    first = store.get_script('daily')
    first['metadata']['effects'] = 'changed'
    assert store.get_script('daily')['metadata']['effects'] == 'read_only'
    before = len(decodes)
    with configured_secret_redaction(('synthetic-label',)):
        assert store.get_script('daily')['name'] == '<redacted>'
    assert store.get_script('daily')['name'] == 'synthetic-label'
    assert before <= 1


def test_host_policy_refreshes_without_reusing_a_missing_directory(layout):
    app, home, work, _ = layout
    added = home / 'data' / 'source_manifests'

    def snapshot():
        declared = host_sandbox_paths(app, home)
        runner = ScriptRunner(home, workspace_root=work, host_path_protection=declared, network_enabled=False)
        actual = runner.host_path_protection
        assert actual.readonly == tuple(p.resolve(strict=False) for p in declared.readonly)
        assert actual.hidden == tuple(p.resolve(strict=False) for p in declared.hidden)
        return actual

    original = snapshot()
    assert added not in original.hidden
    added.mkdir(parents=True)
    assert added in snapshot().hidden
