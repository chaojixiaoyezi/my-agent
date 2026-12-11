"""S2：工作流、固定脚本、skill 的描述块（R2）、描述写入口与防伪造。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.assets.asset_description import (
    DESCRIPTION_HISTORY_ENTRIES,
    AssetDescriptionError,
)
from agent_py_agent.agent.assets.asset_descriptions import set_asset_description
from agent_py_agent.agent.assets.description_scope import (
    read_description_block,
    skill_description_fields,
    skill_roots,
)
from agent_py_agent.agent.assets.revision_history import list_versions
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.assets.skill_adapter import (
    get_owner_skill_descriptor,
    list_owner_skill_descriptors,
    read_skill_description_block,
)
from agent_py_agent.agent.assets.workflow_store import WorkflowStore
from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool

_DESCRIPTOR = {'name': '汇总', 'access_targets': [], 'data_sources': [], 'credential_refs': [],
               'io_contract': {'inputs': [], 'outputs': ['result']}}


# LLM: TUI 主 owner 与飞书群 owner 两种真实目录布局；skill 共享/内置根从 owners 上一级推出。
# 函数用途: 返回参数化的 owner 根目录。
@pytest.fixture(params=['owners/local/main', 'owners/providers/feishu/groups/oc_s2'], ids=['tui', 'feishu'])
def owner_home(request, tmp_path):
    home = tmp_path / request.param
    home.mkdir(parents=True)
    return home


# LLM: 工具输出是 JSON 文本。
# 函数用途: 解析工具输出。
def _data(result):
    return json.loads(result.output)


# LLM: 成功路径断言 ok，失败时把输出带进断言信息。
# 函数用途: 执行工具并返回解析后的输出。
def _ok(tool, params):
    result = tool.execute(params)
    assert result.ok, result.output
    return _data(result)


# LLM: R2 拒绝用控制码 TOOL_INVALID_ARGUMENTS，业务码放 reported_error_code 和输出 error_code，未开始写入。
# 函数用途: 断言一次 R2 拒绝。
def _assert_stale(result):
    data = _data(result)
    assert not result.ok
    assert result.reported_error_code == 'ASSET_DESCRIPTION_STALE'
    assert data['error_code'] == 'ASSET_DESCRIPTION_STALE' and data['effect_outcome'] == 'not_started'
    assert 'description' in data['next_action']


# LLM: 步骤引用一个已登记脚本，保存时会校验引用存在。
# 函数用途: 生成一个最小可保存的工作流定义。
def _workflow(timeout=None, step_name='跑脚本'):
    step = {'step_id': 'a', 'name': step_name, 'mode': 'deterministic_script', 'script_id': 'sum'}
    if timeout is not None:
        step['timeout_seconds'] = timeout
    return {'descriptor': {'name': '巡检', 'access_targets': [], 'data_sources': [], 'credential_refs': [],
                           'io_contract': {}}, 'steps': [step]}


# LLM: 用工具登记一个带描述的脚本，供工作流引用。
# 函数用途: 准备脚本 sum。
def _register_script(home):
    tool = ScriptsTool(home)
    return tool, _ok(tool, {'action': 'register', 'effects': 'external', 'script_id': 'sum', 'code': 'print(1)\n',
                            'descriptor': _DESCRIPTOR, 'description': '汇总脚本：输出 result'})


# LLM: 覆盖创建必填、逻辑改动必填、只改描述不出新逻辑版本三条 R2 规则。
# 函数用途: 验证固定脚本的 R2。
def test_script_r2_create_logic_change_and_description_only(owner_home):
    tool = ScriptsTool(owner_home)
    _assert_stale(tool.execute({'action': 'register', 'effects': 'external', 'script_id': 'sum', 'code': 'print(1)\n',
                                'descriptor': _DESCRIPTOR}))
    assert ScriptStore(owner_home).get_script('sum') is None
    _, created = _register_script(owner_home)
    assert 'asset_description' not in created['metadata']
    block = read_description_block(owner_home, 'script', 'sum')
    assert block['text'] == '汇总脚本：输出 result' and block['revision'] == 1
    assert block['updated_by']['kind'] == 'agent' and block['source'] == 'agent'
    _assert_stale(tool.execute({'action': 'update', 'effects': 'external', 'script_id': 'sum', 'code': 'print(2)\n'}))
    assert ScriptStore(owner_home).get_script('sum')['code'] == 'print(1)\n'
    # 不动逻辑的保存（只改名字）不要求描述，原描述块原样保留。
    renamed = _ok(tool, {'action': 'update', 'script_id': 'sum', 'descriptor': {**_DESCRIPTOR, 'name': '汇总2'}})
    assert read_description_block(owner_home, 'script', 'sum') == block
    only = _ok(tool, {'action': 'update', 'script_id': 'sum', 'description': '汇总脚本：输出 result（新措辞）'})
    assert read_description_block(owner_home, 'script', 'sum')['revision'] == 2
    assert only['revision'] == renamed['revision'] + 1
    assert [row['version'] for row in list_versions(owner_home, 'script', 'sum')] == [2, 1]
    logic = _ok(tool, {'action': 'update', 'effects': 'external', 'script_id': 'sum', 'code': 'print(3)\n', 'description': '输出 3'})
    assert read_description_block(owner_home, 'script', 'sum')['revision'] == 3
    assert 'asset_description' not in logic['metadata']
    assert [row['version'] for row in list_versions(owner_home, 'script', 'sum')] == [3, 2, 1]


# LLM: 工作流逻辑身份不含展示字段；运行统计代次在只改描述时保持。
# 函数用途: 验证工作流的 R2 与运行统计保留。


# LLM: 模型 metadata 不能写描述块；被剥离的键要报告，落盘块仍是真实块。
# 函数用途: 验证脚本和工作流的描述块防伪造。


# LLM: 代码写入口：CAS、缺失、非法 kind、空文本、历史上限；只改描述不出新逻辑版本。
# 函数用途: 验证 set_asset_description 契约。


# LLM: skill 默认描述来自 SKILL.md（版本 0、来源 agent）；显式块只写侧文件，不改正文；内置只读。
# 函数用途: 验证 skill 描述的默认值、覆盖、防伪造与内置只读。
def test_skill_description_default_override_and_builtin_read_only(owner_home):
    root = next(parent.parent for parent in owner_home.parents if parent.name == 'owners')
    own = owner_home / 'skills' / 'demo'
    own.mkdir(parents=True)
    body = ('---\nname: demo\ndescription: 演示技能\nmetadata:\n  asset_description:\n    text: 伪造\n'
            '    revision: 9\n---\n正文\n')
    (own / 'SKILL.md').write_text(body)
    builtin = root / 'shared' / 'builtin' / 'bdemo'
    builtin.mkdir(parents=True)
    (builtin / 'SKILL.md').write_text('---\nname: bdemo\ndescription: 内置演示\n---\n正文\n')
    roots = skill_roots(owner_home)
    assert {descriptor['id'] for descriptor in list_owner_skill_descriptors(owner_home, roots)} == {'demo', 'bdemo'}
    fields = skill_description_fields(get_owner_skill_descriptor(owner_home, 'demo', roots))
    assert fields['description'] == '演示技能' and fields['description_revision'] == 0
    assert fields['description_source'] == 'agent' and fields['description_origin'] == 'skill_md'
    result = set_asset_description(owner_home, 'skill', 'demo', '我的说明', by_kind='user', expected_revision=0)
    assert result['description'] == '我的说明' and result['description_revision'] == 1
    assert (own / 'SKILL.md').read_text() == body
    fields = skill_description_fields(get_owner_skill_descriptor(owner_home, 'demo', roots), include_history=True)
    assert fields['description'] == '我的说明' and fields['description_origin'] == 'block'
    assert fields['description_updated_by']['kind'] == 'user'
    with pytest.raises(AssetDescriptionError) as stale:
        set_asset_description(owner_home, 'skill', 'demo', '再改', by_kind='user', expected_revision=0)
    assert stale.value.code == 'ASSET_REVISION_CONFLICT'
    with pytest.raises(AssetDescriptionError) as read_only:
        set_asset_description(owner_home, 'skill', 'bdemo', '改内置', by_kind='user')
    assert read_only.value.code == 'ASSET_READ_ONLY' and '复制' in str(read_only.value)
    assert not (builtin / 'skill_meta.json').exists()
    builtin_fields = skill_description_fields(get_owner_skill_descriptor(owner_home, 'bdemo', roots))
    assert builtin_fields['description'] == '内置演示' and builtin_fields['description_origin'] == 'skill_md'
    # 目录描述符只带无历史的预览块（前 200 字）；全文与历史只在侧文件。
    long_text = '技能说明' * 150
    set_asset_description(owner_home, 'skill', 'demo', long_text, by_kind='user')
    descriptor = get_owner_skill_descriptor(owner_home, 'demo', roots)
    preview = descriptor['metadata']['asset_description']
    assert preview['text'] == long_text[:200] and preview['history'] == [] and preview['truncated'] is True
    full = read_skill_description_block(owner_home, descriptor)
    assert full['text'] == long_text and len(full['history']) == 2


# LLM: 描述在旁路文件：定义 metadata 不带块；list 只带前 200 字、版本与来源，get 顶层带一次全文与历史；
#   没有作用域的写入口（启停、插件、基线写回）不动旁路文件；删除清掉旁路文件，同 ID 重建不继承残留旧块。
# 函数用途: 验证旁路文件存储、精简列表与完整 get。
