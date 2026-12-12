"""S2：固定脚本和技能的描述块（R2）、描述写入口与防伪造。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.assets.asset_description import AssetDescriptionError
from agent_py_agent.agent.assets.asset_descriptions import set_asset_description
from agent_py_agent.agent.assets.description_scope import (
    read_description_block,
    skill_description_fields,
    skill_roots,
)
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.assets.skill_adapter import (
    get_owner_skill_descriptor,
    list_owner_skill_descriptors,
    read_skill_description_block,
)
from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool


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


# 函数用途: 准备脚本 sum。
def _register_script(home):
    tool = ScriptsTool(home)
    return tool, _ok(tool, {'action': 'save', 'effects': 'read_only', 'script_id': 'sum', 'code': 'print(1)\n',
                            'description': '汇总脚本：输出 result'})


# LLM: 覆盖创建必填、逻辑改动必填、描述块写入与防伪造。
# 函数用途: 验证固定脚本的 save 描述持久化。
def test_script_r2_create_logic_change_and_description_only(owner_home):
    tool = ScriptsTool(owner_home)
    missing_desc = tool.execute({'action': 'save', 'effects': 'read_only', 'script_id': 'sum', 'code': 'print(1)\n'})
    assert not missing_desc.ok and missing_desc.effect_outcome == 'not_started'
    assert ScriptStore(owner_home).get_script('sum') is None
    _, created = _register_script(owner_home)
    assert created['saved'] is True and created['description'] == '汇总脚本：输出 result'
    block = read_description_block(owner_home, 'script', 'sum')
    assert block['text'] == '汇总脚本：输出 result' and block['revision'] == 1
    assert block['updated_by']['kind'] == 'agent' and block['source'] == 'agent'
    missing_update = tool.execute({'action': 'save', 'effects': 'read_only', 'script_id': 'sum', 'code': 'print(2)\n'})
    assert not missing_update.ok and missing_update.effect_outcome == 'not_started'
    assert ScriptStore(owner_home).get_script('sum')['code'] == 'print(1)\n'
    only = _ok(tool, {'action': 'save', 'effects': 'read_only', 'script_id': 'sum', 'code': 'print(1)\n', 'description': '汇总脚本：输出 result（新措辞）'})
    assert read_description_block(owner_home, 'script', 'sum')['revision'] == 2
    assert only['revision'] >= 2
    logic = _ok(tool, {'action': 'save', 'effects': 'read_only', 'script_id': 'sum', 'code': 'print(3)\n', 'description': '输出 3'})
    assert read_description_block(owner_home, 'script', 'sum')['revision'] == 3
    assert 'asset_description' not in (ScriptStore(owner_home).get_script('sum').get('metadata') or {})
    assert logic['revision'] >= only['revision']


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
