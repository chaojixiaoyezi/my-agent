"""真实 subprocess 验证 UTF-8 大输入，不把无 E2BIG 外推成平台隔离验收。"""

import pytest

from agent_py_agent.agent.workflows import ScriptRunner
from agent_py_agent.tests.test_workflow_script_engine import script


@pytest.mark.parametrize('length', [8192 - len('{"value": ""}'), 8193 - len('{"value": ""}')])
def test_input_inline_threshold_and_original_stdin(tmp_path, length):
    script(tmp_path, '''import json, os, sys
raw = sys.stdin.read()
if len(raw.encode()) <= 8192:
    assert os.environ['MY_AGENT_SCRIPT_INPUT_JSON'] == raw
    assert os.environ['MY_AGENT_SCRIPT_INPUT_MODE'] == 'inline'
else:
    assert 'MY_AGENT_SCRIPT_INPUT_JSON' not in os.environ
    assert os.environ['MY_AGENT_SCRIPT_INPUT_MODE'] == 'file'
print(json.dumps({'value': len(json.loads(raw)['value'])}))
''', metadata={'script_input_protocol': 'script-input.v2'})
    result = ScriptRunner(tmp_path).run_script('collect', {'value': 'x' * length})
    assert result.ok, result.escalation_context
    assert result.output_data == {'value': length}


def test_legacy_large_env_consumer_gets_explicit_migration_error(tmp_path):
    script(tmp_path, 'import os; print(os.environ.get("MY_AGENT_SCRIPT_INPUT_JSON", "{}"))')
    result = ScriptRunner(tmp_path).run_script('collect', {'value': 'x' * 200000})
    assert result.error_code == 'SCRIPT_INPUT_PROTOCOL_REQUIRED'
    assert result.phase == 'preflight' and result.effect_outcome == 'not_started'


def test_one_byte_over_output_limit_still_rejected(tmp_path):
    script(tmp_path, 'import sys; sys.stdout.write("x" * (1024 * 1024 + 1))')
    result = ScriptRunner(tmp_path).run_script('collect')
    assert result.error_code == 'SCRIPT_OUTPUT_LIMIT'
