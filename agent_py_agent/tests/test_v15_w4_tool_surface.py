"""使用真实临时Store验证资产工具公开动作和读取投影。"""
import json

import pytest

from agent_py_agent.agent.assets.revision_history import latest_version
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool


# LLM: 仅构造临时测试资产，不读取当前用户资产。
# 函数用途: 提供满足标准Key的脚本参数。
def script_params(*, metadata=None, code='print(1)\n'):
    return {'action': 'register', 'effects': 'external', 'description': '测试描述', 'script_id': 'demo', 'code': code, 'descriptor': {
        'name': 'demo', 'access_targets': [], 'data_sources': [], 'credential_refs': [],
        'io_contract': {}, 'metadata': metadata or {}}}


# LLM: 步骤绑定是真实结构化引用，不运行脚本。
# 函数用途: 提供工作流创建参数。
def workflow_params(*, metadata=None):
    return {'action': 'save', 'description': '测试描述', 'workflow_id': 'flow', 'definition': {'descriptor': {
        'name': 'flow', 'access_targets': [], 'data_sources': [], 'credential_refs': [],
        'io_contract': {}, 'metadata': metadata or {}}, 'steps': [
            {'step_id': 'fetch', 'name': 'fetch', 'mode': 'deterministic_script', 'script_id': 'demo'}]}}


# LLM: 断言工具实际成功，禁止将调用本身当作业务通过。
# 函数用途: 调用公开工具并解析原回执。
def call(tool, params):
    result = tool.execute(params)
    assert result.ok, result.output
    return json.loads(result.output)


# LLM: 非规范提示经W1纯函数处理，重存不产生新发布版本。
# 函数用途: 验证两个资产的归一化、L1字段和版本去重。


# LLM: 草稿只在W1独立草稿根，发布失败不能清掉可重试草稿。
# 函数用途: 验证draft/publish的版本、摘要及删除行为。


# LLM: 版本回滚必须追加版本，旧不可变记录和旧代码不能被替换。
# 函数用途: 验证两个工具的rollback及versions动作。


# LLM: 历史读取动作没有当前asset也能读取；执行不猜最新版。
# 函数用途: 验证删除后versions仍可用且无效版本结构化失败。
def test_history_after_delete_and_missing_version(tmp_path):
    tool = ScriptsTool(tmp_path)
    call(tool, script_params())
    call(tool, {'action': 'delete', 'script_id': 'demo'})
    assert call(tool, {'action': 'versions', 'script_id': 'demo'})['versions'][0]['version'] == 1
    result = tool.execute({'action': 'rollback', 'script_id': 'demo', 'to_version': 99, 'expected_revision': 0})
    assert not result.ok and result.effect_outcome != 'confirmed'


# LLM: W5是同波次合同；独立替身只检查tool到engine的明确keyword，不冒称真实执行链通过。
# 函数用途: 验证version只在请求时透传，且原并发策略保持。


# LLM: 状态只读注入run-store；替身不准创建重型engine，旧活动run不应被终态挤走。
# 函数用途: 验证monitor来源、版本、步骤和防御性批次读取。


# LLM: publish的最后一步必须等历史发表成功，失败不能丢草稿或宣称confirmed。
# 函数用途: 反证历史失败时保留可重试的草稿。
