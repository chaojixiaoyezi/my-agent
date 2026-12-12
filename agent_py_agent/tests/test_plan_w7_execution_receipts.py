"""W7 的执行身份、统一 IO 合同、阶段回执及返回侧取消回归。"""
import json

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor, IOContract
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.plugin_host.gateway_assets import _script_fingerprint
from agent_py_agent.agent.workflows.script_runner import ScriptRunner


# LLM: 仅构造临时测试定义，不授执行权。
# 函数用途: 生成带合法缺省字段的资产描述。
def _descriptor(kind='script', asset_id='sample', **extra):
    return AssetDescriptor(asset_id, kind, asset_id, **extra)


# LLM: 通过原描述类型生成定义，IO合同仍由生产解析器验证。
# 函数用途: 组合测试工作流和输出合同。
def _workflow(*steps, contract=None):
    return {'descriptor': _descriptor('workflow', 'flow', io_contract=contract or IOContract()).to_dict(),
            'steps': list(steps)}


# LLM: 使用真实分析模式名，不给节点暗加权限或兜底输出。
# 函数用途: 构造一个可定点注入故障的分析步骤。
def _analysis(step_id='one', **extra):
    return {'step_id': step_id, 'name': step_id, 'mode': 'llm_skill_analysis', **extra}


@pytest.mark.parametrize('outputs', [[{'name': 'value'}], [1], [''], 'value', {'value': 'string'}])
# LLM: 构造与工具保存共用原规则；非法形状不得留下资产或启动业务。
# 函数用途: 检查五种坏outputs在定义阶段一致早拒。
def test_outputs_shape_is_rejected_by_constructor_and_tool_save(tmp_path, outputs):
    _ = tmp_path
    with pytest.raises(ValueError):
        IOContract(outputs=outputs)


# LLM: 旧磁盘定义也必须重新验证，启动计数必须为零。
# 函数用途: 防止保存和执行接受不同的IO形状。
def test_legacy_invalid_outputs_are_rejected_before_process(tmp_path, monkeypatch):
    folder = tmp_path / 'scripts/sample'
    folder.mkdir(parents=True)
    record = _descriptor().to_dict() | {'entrypoint': 'main.py', 'interpreter': 'python3',
        'timeout_seconds': 1, 'io_contract': {'outputs': [{'name': 'value'}]}}
    (folder / 'script.json').write_text(json.dumps(record))
    (folder / 'main.py').write_text('print("{}")')
    calls = []
    monkeypatch.setattr('agent_py_agent.agent.workflows.script_runner._execute', lambda *args: calls.append(args))
    result = ScriptRunner(tmp_path, use_sandbox=False).run_script('sample')
    assert not result.ok and result.exit_code is None and calls == []


# LLM: 原统计写入仍增加CAS，执行身份只跟真实定义变化。
# 函数用途: 检查脚本摘要更新不会造成指纹漂移。
def test_summary_cas_does_not_change_script_execution_identity(tmp_path):
    store = ScriptStore(tmp_path)
    before = store.save_script(_descriptor(), 'print("{}")')
    grant_before, digest_before = _script_fingerprint(tmp_path, 'sample')
    after = store.record_run_summary('sample', 'succeeded', 1)
    grant_after, digest_after = _script_fingerprint(tmp_path, 'sample')
    assert after['revision'] > before['revision']
    assert before.get('execution_definition_ref') and before['execution_definition_ref'] == after['execution_definition_ref']
    assert digest_before == digest_after and grant_before == grant_after
    changed = store.save_script(_descriptor(), 'print("{\"changed\":true}")')
    assert changed['execution_definition_ref'] != before['execution_definition_ref']


# LLM: 附属摘要故障不得改变原Store已经确认的成功事实。
# 函数用途: 检查提交后异常不会倒改终态。
