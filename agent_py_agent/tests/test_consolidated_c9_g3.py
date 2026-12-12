"""Wave 3 consolidated tests (shard c9, group 3: test_v15_w3_turn_recommendations.py, test_v15_w4_diff_impact.py, test_v15_w4_path_guard.py, test_v15_w4_tool_guards.py, test_v15_w4_version_hook.py, test_v15_w5_analysis_gate.py, test_v15_w5_pinned_execution.py)."""
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets import _AssetStore
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.revision_history import (
    blob_get,
    get_version,
    latest_version,
    list_versions,
)
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.capability import turn_recommendations as module
from agent_py_agent.agent.path_access_policy import PathAccessPolicy
from agent_py_agent.agent.workflows.models import ScriptExecutionResult

# ============================================================================
# Source: agent_py_agent/tests/test_v15_w3_turn_recommendations.py
# ============================================================================

# LLM: 只生成正式描述符字段，不向产品注入测试专用状态。
# 函数用途: 构造有IO合同和可选绑定的资产。
def asset(kind, identifier, *, refs=None, metadata=None, name=None, revision=1):
    return AssetDescriptor(identifier, kind, name or identifier, revision=revision,
        io_contract={'inputs': ['indicator', 'scope'], 'outputs': ['result', 'evidence_refs']},
        refs=refs or {}, metadata=metadata or {}).to_dict()


# LLM: 输出逐行JSON保持完整，测试不依赖自然语言推断机器决定。
# 函数用途: 解析推荐项的结构化字段。
def cards(text):
    return [json.loads(line[2:]) for line in text.splitlines() if line.startswith('- {')]


# LLM: 所有侧文件只写pytest私有根，不访问真实Owner。
# 函数用途: 准备一个合法JSON侧文件。
def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


# LLM: 监控经标准refs引用父工作流，子脚本不能因折叠而丢失推荐资格。
# 函数用途: 建立I6的真实描述符和两条已知坑。
def i6_case(tmp_path):
    rows = [asset('workflow', 'W', refs={'scripts': ['S']}), asset('script', 'S')]
    monitors = [asset('monitor', 'monitor48', name='监控', refs={'workflows': ['W']}, metadata={'alias': 'job48'})]
    write_json(tmp_path / 'data/asset_evolution/pitfalls/script/S.json', {
        'schema_version': 'asset_pitfalls.v1', 'kind': 'script', 'asset_id': 'S',
        'entries': [{'text': '先验证scope边界'}, {'text': '保留原始证据引用'}],
    })
    return rows, monitors


# LLM: 直接验证规范字段与整段确定性，不把函数存在当成通过。
# 函数用途: 覆盖I6、EC1和同输入同字节。
def test_i6_lists_parent_child_contract_alias_and_pitfalls(tmp_path):
    rows, monitors = i6_case(tmp_path)
    text = module.render_turn_recommendations('job48 告警处理', rows, owner_home=tmp_path, monitors=monitors)
    assert text.startswith('## 本轮推荐的固定方法\n')
    by_id = {row['id']: row for row in cards(text)}
    assert set(by_id) == {'W', 'S'}
    assert by_id['S']['inputs'] == ['indicator', 'scope']
    assert by_id['S']['outputs'] == ['result', 'evidence_refs']
    assert by_id['S']['known_pitfalls'] == ['保留原始证据引用', '先验证scope边界']
    assert by_id['W']['bound_methods'] == ['script:S']
    assert '⏰ job48' in text and '优先调用' in text
    assert all('monitor_alias:job48' in row['matched_by'] for row in by_id.values())
    assert text == module.render_turn_recommendations('job48 告警处理', rows, owner_home=tmp_path, monitors=monitors)


# LLM: 每一评分来源都有独立资产，计分只影响软推荐而不授予动作。
# 函数用途: 验证权重、稳定并列顺序和top5下界。
def test_scoring_and_total_tie_order():
    rows = [asset('script', 'z', metadata={'trigger_matchers': {'intent_keywords': ['排查']}}),
            asset('workflow', 'w', metadata={'trigger_matchers': {'indicator_types': ['ipv4']}}),
            asset('script', 'delivery', name='信号查询', metadata={'trigger_matchers': {'alert_sources': ['sensor-a']}}),
            asset('script', 'a', metadata={'trigger_matchers': {'intent_keywords': ['排查']}})]
    index = module.build_recommendation_index(rows)
    ranked = index.match('{"source":"sensor-a","text":"排查 8.8.8.8"}')
    assert [row['id'] for row in ranked] == ['delivery', 'w', 'a', 'z']
    assert [row['score'] for row in ranked] == [40, 30, 20, 20]
    assert len(cards(module.render_turn_recommendations('排查', rows))) == 2


# LLM: 大目录不得溢出预算或输出截断JSON；最低排名可按合同被裁掉。
# 函数用途: 验证50个命中项的硬预算。
def test_cap_holds_with_fifty_matching_assets(tmp_path):
    rows = [asset('script', f'asset-{number:02d}', name='方法' * 50,
                  metadata={'trigger_matchers': {'intent_keywords': ['排查']}}) for number in range(50)]
    text = module.render_turn_recommendations('排查', rows, owner_home=tmp_path)
    assert 3 <= len(cards(text)) <= 5
    assert len(text.encode('utf-8')) <= 4 * module.TURN_RECOMMENDATION_MAX_TOKENS
    assert cards(text)[0]['id'] == 'asset-00'


# LLM: 隐藏composition永不推荐，但其监控别名应标注到可见base和子项。
# 函数用途: 验证隐藏组合重定向。
def test_hidden_composition_alias_is_redirected_to_visible_base():
    rows = [asset('workflow', 'base', refs={'scripts': ['child']}), asset('script', 'child'),
            asset('workflow', 'hidden', metadata={'hidden': True, 'composition': {'base_workflow_id': 'base'}})]
    monitors = [asset('monitor', 'm', refs={'workflows': ['hidden']}, metadata={'alias': 'job48'})]
    found = cards(module.render_turn_recommendations('job48', rows, monitors=monitors))
    assert {row['id'] for row in found} == {'base', 'child'}
    assert all(row['monitor_aliases'] == ['job48'] for row in found)


# LLM: 同一owner内重名监控不能静默挑一个目标；不同owner输入不会共用绑定。
# 函数用途: 验证别名歧义完整列候选。
def test_ambiguous_alias_lists_both_targets():
    rows = [asset('workflow', 'one'), asset('workflow', 'two')]
    monitors = [asset('monitor', f'm-{name}', refs={'workflows': [name]}, metadata={'alias': 'job48'}) for name in ('one', 'two')]
    assert {row['id'] for row in cards(module.render_turn_recommendations('JOB48', rows, monitors=monitors))} == {'one', 'two'}
    assert module.render_turn_recommendations('job480', rows, monitors=monitors) == ''


# LLM: 相同库存缓存同一纯索引，revision变化才切换实例；不在匹配中读取文件。
# 函数用途: 验证库存摘要缓存复用与失效。
def test_index_reuse_and_revision_invalidation():
    rows = [asset('script', 'one'), asset('workflow', 'two')]
    first = module.build_recommendation_index(rows)
    assert first is module.build_recommendation_index(list(reversed(rows)))
    changed = module.build_recommendation_index([{**rows[0], 'revision': 2}, rows[1]])
    assert changed is not first and changed.digest != first.digest


# LLM: 不良可选字段按缺失处理，不应击穿整个推荐或读取其他owner。
# 函数用途: 验证容错、便签上限、在用上限与路径隔离。
def test_malformed_fields_in_use_and_owner_scoped_notes(tmp_path):
    rows = [asset('script', 'one', metadata={'trigger_matchers': ['bad']})]
    write_json(tmp_path / 'data/asset_evolution/pitfalls/script/one.json', {'entries': 'bad'})
    notes = [{'file_name': f'doc-{number}.pdf', 'relative_path': f'media/input/{number}', 'text_excerpt': 'API说明'} for number in range(8)]
    notes.append({'file_name': 'FOREIGN', 'relative_path': '../foreign/private.pdf'})
    write_json(tmp_path / 'media/recent_inbound_notes.json', {'schema_version': 'inbound_notes.v1', 'entries': notes})
    text = module.render_turn_recommendations('one', rows, owner_home=tmp_path, in_use_method_ids=tuple(f'owner:method-{i}' for i in range(12)))
    assert '在用:' in text and 'owner:method-7' in text and 'owner:method-8' not in text
    assert '最近收到的文件:' in text and 'doc-7.pdf' in text and 'doc-2.pdf' not in text and 'FOREIGN' not in text
    (tmp_path / 'media/recent_inbound_notes.json').write_text('{broken')
    assert '最近收到的文件:' not in module.render_turn_recommendations('one', rows, owner_home=tmp_path)
    other = tmp_path / 'other-owner'
    write_json(other / 'media/recent_inbound_notes.json', {'entries': [{'file_name': 'PRIVATE-OTHER', 'relative_path': 'media/input/a'}]})
    (tmp_path / 'media/recent_inbound_notes.json').unlink()
    (tmp_path / 'media/recent_inbound_notes.json').symlink_to(other / 'media/recent_inbound_notes.json')
    assert 'PRIVATE-OTHER' not in module.render_turn_recommendations('one', rows, owner_home=tmp_path)


# LLM: 缺资产、无命中和无辅助信息保持原字节；纯Skill不制造固定资产段。
# 函数用途: 验证空段以及只有在用或便签时的合法尾段。
def test_empty_and_optional_only_sections(tmp_path):
    assert module.render_turn_recommendations('hello', []) == ''
    assert module.render_turn_recommendations('one', [asset('skill', 'one')]) == ''
    assert module.render_turn_recommendations('unrelated', [asset('script', 'one')]) == ''
    assert '在用:' in module.render_turn_recommendations('', [], in_use_method_ids=('owner:one',))
    write_json(tmp_path / 'media/recent_inbound_notes.json', {'entries': [{'file_name': 'doc.pdf', 'relative_path': 'media/input/doc'}]})
    assert '最近收到的文件:' in module.render_turn_recommendations('', [], owner_home=tmp_path)


# LLM: 调用真实接缝核对稳定目录与动态尾段隔离，不改builder或Router。
# 函数用途: 验证推荐实际接入本轮运行入口。
def test_resolve_tool_sections_wires_tier2_only_to_recommendations(tmp_path):
    from agent_py_agent.agent.agent_core.runtime.loop_support import (
        ToolSectionsRequest,
        _resolve_tool_sections,
    )
    from agent_py_agent.agent.assets.script_store import ScriptStore
    from agent_py_agent.tests.test_tool_default_deferral import _agent

    agent = _agent(tmp_path)
    ScriptStore(agent.home_paths.owner_home_dir).save_script(
        AssetDescriptor('match-ip', 'script', '地址查询', metadata={'trigger_matchers': {'indicator_types': ['ipv4']}}), 'print("unused")')
    snapshot = agent.tools.runtime_snapshot()
    request = ToolSectionsRequest(agent, '8.8.8.8', None, snapshot, SimpleNamespace(source_protocol='native'))
    catalog, recommendations = _resolve_tool_sections(request)
    assert '## 本轮推荐的固定方法' in recommendations and 'match-ip' in recommendations
    assert '## 本轮推荐的固定方法' not in catalog
    assert catalog == _resolve_tool_sections(replace(request, user_prompt='hello'))[0]
    assert '## 本轮推荐的固定方法' not in _resolve_tool_sections(replace(request, context_scope='task_local'))[1]


# LLM: 走真实run到provider发包，附件字节仅pytest样本；网络和模型回复由既有本地socket替身提供。
# 函数用途: 否定只在纯提取器支持图片而主回合漏传媒体元数据的断线。
def test_real_run_passes_image_metadata_into_fixed_method_matcher(tmp_path, monkeypatch):
    import base64

    from agent_py_agent.agent.assets.script_store import ScriptStore
    from agent_py_agent.agent.conversation.input_media import import_input_media_bytes
    from agent_py_agent.tests.test_compactcall_websocket import _Probe, _run_params, _setup

    agent, thread, prior, records = _setup(tmp_path, monkeypatch, False)
    ScriptStore(agent.home_paths.owner_home_dir).save_script(AssetDescriptor('inspect-image', 'script', '图像关联',
        metadata={'trigger_matchers': {'indicator_types': ['image_attachment']}}), 'print("never executed")')
    png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a0f8AAAAASUVORK5CYII=')
    media = import_input_media_bytes(png, agent.home_paths.owner_home_dir / 'media/input')
    params = _run_params(agent, thread, prior, records)
    params = replace(params, task_attributes={**params.task_attributes, 'input_media': [media]})
    probe = _Probe(monkeypatch, False, live=False)
    assert agent.run('处理这张图', params=params).response == '完成'
    wire = json.dumps(probe.calls[0]['body']['input'], ensure_ascii=False)
    assert '## 本轮推荐的固定方法' in wire and 'inspect-image' in wire


def test_typed_inventory_reuses_validation_but_rechecks_mutable_secret_fields(monkeypatch):
    descriptor = AssetDescriptor('typed', 'script', 'typed', metadata={
        'trigger_matchers': {'intent_keywords': ['排查']}})
    expected = module.render_turn_recommendations('排查', [descriptor.to_dict()])
    # frozen 描述符仍含可变容器；不能以类型或缓存替代每次安全投影。
    descriptor.metadata['api_key'] = 'private-fixture-only'
    descriptor.metadata['trigger_matchers']['intent_keywords'].append('Bearer private-fixture-only')
    expected_changed = module.render_turn_recommendations('排查', [descriptor.to_dict()])
    def unexpected(*args, **kwargs):
        pytest.fail('typed descriptor was serialized and reconstructed')
    monkeypatch.setattr(AssetDescriptor, 'from_dict', unexpected)
    actual = module.render_turn_recommendations('排查', [descriptor])
    assert actual == expected_changed == expected
    assert 'private-fixture-only' not in actual


def test_inventory_preserves_same_call_skill_values_only_when_requested(tmp_path, monkeypatch):
    from agent_py_agent.agent.assets import monitor_adapter
    from agent_py_agent.agent.assets.script_store import ScriptStore
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    agent = SimpleAgent(AgentConfig(model_backend='echo', my_agent_home=str(tmp_path / 'home')), workspace)
    ScriptStore(agent.home_paths.owner_home_dir).save_script(AssetDescriptor('entry', 'script', 'entry'), 'pass')
    monkeypatch.setattr(monitor_adapter, 'list_monitor_badges', lambda *args: [])
    entry = SimpleNamespace(stable_id='owner:skill:test', name='测试技能', description='公开名卡', source='owner')
    skill_snapshot = SimpleNamespace(owner_id=agent.home_paths.owner_id, workspace_root=str(workspace),
                                     enabled_entries=lambda: [entry])
    monkeypatch.setattr(agent, 'current_skill_snapshot', lambda: skill_snapshot)
    snapshot = agent.tools.runtime_snapshot()
    ordinary, monitors, _ = module.inventory_for_agent(agent, runtime_snapshot=snapshot)
    typed, typed_monitors, _ = module.inventory_for_agent(agent, runtime_snapshot=snapshot, preserve_descriptors=True)
    assert all(isinstance(row, dict) for row in ordinary)
    assert isinstance(typed[-1], AssetDescriptor)
    assert [row.to_dict() if isinstance(row, AssetDescriptor) else row for row in typed] == ordinary
    assert module.render_turn_recommendations('entry', ordinary, monitors=monitors) == module.render_turn_recommendations('entry', typed, monitors=typed_monitors)


def test_descriptor_subclass_projection_keeps_original_validation_and_whitelist():
    class ExternalDescriptor(AssetDescriptor):
        def to_dict(self):
            return {**super().to_dict(), 'id': '../invalid', 'external_extra': 'ignored'}
    assert module._inventory_rows([ExternalDescriptor('safe', 'script', 'safe')]) == []
    class ExtraDescriptor(AssetDescriptor):
        def to_dict(self):
            return {**super().to_dict(), 'external_extra': 'ignored'}
    expected = module._inventory_rows([AssetDescriptor('safe', 'script', 'safe').to_dict()])
    assert module._inventory_rows([ExtraDescriptor('safe', 'script', 'safe')]) == expected


# ============================================================================
# Source: agent_py_agent/tests/test_v15_w4_diff_impact.py
# ============================================================================

# LLM: code_diff按实际输出行计预算，不能用截断后的统计伪装完整差异。
# 函数用途: 验证脚本字段差异、统一diff容量及单行摘要。


# LLM: 步骤按step_id而非列表下标对齐，未变内容不能再展开。
# 函数用途: 验证新增/变更/未变步骤的结构化差异。


# LLM: impact比较当前对目标版本的输入输出字段，不执行或升级任何监控。
# 函数用途: 验证workflow影响报告中的IO字段及依赖投影。




# ============================================================================
# Source: agent_py_agent/tests/test_v15_w4_path_guard.py
# ============================================================================

# LLM: 两种模式不得绕过同一个canonical owner存储保护。
# 函数用途: 验证受管资产目录读写有别且workspace不受影响。
@pytest.mark.parametrize('collection,hint', [('scripts', 'scripts(action=update)'), ('workflows', 'workflows(action=save)')])
def test_owner_assets_readable_but_not_file_writable(tmp_path, collection, hint):
    home = tmp_path / 'owners/local/main'
    home.mkdir(parents=True)
    policy = PathAccessPolicy(mode='full', agent_home_root=tmp_path, owner_scope_root=home)
    path = home / collection / 'demo/main.py'
    assert policy.check(path).allowed
    denied = policy.check_write(path)
    assert not denied.allowed and denied.code == 'PATH_HOST_MANAGED_STORE_BLOCKED'
    assert hint in denied.message
    assert policy.check_write(home / 'tasks/project/.agent' / collection / 'demo/main.py').allowed


# LLM: 新侧账本沿既有H2硬门，不另造路径错误码。
# 函数用途: 验证三个宿主侧账本拒绝文件工具访问。
@pytest.mark.parametrize('name', ['asset_evolution', 'source_manifests', 'asset_extractions'])
def test_side_ledgers_are_host_managed(tmp_path, name):
    home = tmp_path / 'owners/local/main'
    policy = PathAccessPolicy(mode='full', agent_home_root=tmp_path, owner_scope_root=home)
    assert not policy.check_write(home / 'data' / name / 'x.json').allowed


# LLM: Darwin实际路径别名测试，不将模拟casefold当跨平台端到端证明。
# 函数用途: 拒绝大小写和firmlink别名下的资产写入。
@pytest.mark.skipif(sys.platform != 'darwin', reason='Darwin路径别名')
def test_darwin_case_and_realpath_alias(tmp_path):
    home = tmp_path / 'owners/local/main'
    home.mkdir(parents=True)
    policy = PathAccessPolicy(mode='full', agent_home_root=tmp_path, owner_scope_root=home)
    assert not policy.host_write_decision(home / 'Scripts/demo/main.py').allowed
    alias = tmp_path / 'alias'
    alias.symlink_to(home, target_is_directory=True)
    assert not policy.host_write_decision(alias / 'scripts/demo/main.py').allowed


# ============================================================================
# Source: agent_py_agent/tests/test_v15_w4_tool_guards.py
# ============================================================================

# LLM: 注册表只归W12；行为断言与注册断言分开，不能由前一个失败遮住CAS验证。
# 函数用途: 显式保留两个待集成错误码的注册门。
@pytest.mark.parametrize('code', ['ASSET_REVISION_REQUIRED', 'ASSET_DRAFT_NOT_FOUND'])
def test_declared_action_error_registered(code):
    from agent_py_agent.agent.tooling.models import ToolHandlerOutcome

    assert ToolHandlerOutcome('scripts', False, '{}', error_code=code).error_code == code


# ============================================================================
# Source: agent_py_agent/tests/test_v15_w4_version_hook.py
# ============================================================================

# LLM: 只提供临时资产值，不执行代码或发现真实Owner。
# 函数用途: 构造同一脚本的完整描述符。
def descriptor(asset_id='demo', *, metadata=None):
    return AssetDescriptor(asset_id, 'script', asset_id, metadata=metadata or {})


# LLM: 版本断言来自W1公开读取口，不将返回revision误当发布版本。
# 函数用途: 验证首存、空白保存及实质变更的两个计数。
def test_first_save_whitespace_and_substantive_version(tmp_path):
    store = ScriptStore(tmp_path)
    first = store.save_script(descriptor(), 'print(1)\n')
    version = latest_version(tmp_path, 'script', 'demo')
    assert version is not None, '统一提交路径未记录首个正式版本'
    assert version['version'] == 1 and version['storage_revision'] == first['revision']
    same = store.save_script(descriptor(), 'print(1)  \r\n\r\n')
    assert same['revision'] == first['revision'] + 1
    assert latest_version(tmp_path, 'script', 'demo')['version'] == 1
    store.save_script(descriptor(), 'print(2)\n')
    assert [row['version'] for row in list_versions(tmp_path, 'script', 'demo')] == [2, 1]
    assert blob_get(tmp_path, get_version(tmp_path, 'script', 'demo', 1)['code_sha256']) == b'print(1)\n'


# LLM: 测试原始旧资产不经新钩子；只在临时Owner写入合法canonical旧格式。
# 函数用途: 首次覆盖无历史资产时保留legacy v1及新v2。
def test_legacy_preimage_including_renamed_entrypoint(tmp_path):
    root = tmp_path / 'scripts/demo'
    root.mkdir(parents=True)
    payload = descriptor().to_dict() | {'entrypoint': 'old.py', 'interpreter': 'python3',
                                      'timeout_seconds': 120, 'revision': 7}
    (root / 'script.json').write_text(json.dumps(payload))
    (root / 'old.py').write_text('print("old")\n')
    saved = ScriptStore(tmp_path).save_script(descriptor(), 'print("new")\n', entrypoint='new.py', expected_revision=7)
    previous = get_version(tmp_path, 'script', 'demo', 1)
    assert previous is not None, '旧descriptor pre-image尚未冻结'
    assert previous['legacy'] is True and previous['storage_revision'] == 7
    assert blob_get(tmp_path, previous['code_sha256']) == b'print("old")\n'
    assert get_version(tmp_path, 'script', 'demo', 2)['storage_revision'] == saved['revision'] == 8


# LLM: workspace与全局管理视图不生成Owner历史；晋升复用原正式提交路径。
# 函数用途: 验证scope隔离和promote_to_owner的版本。
def test_workspace_unversioned_and_promotion_versioned(tmp_path):
    from agent_py_agent.agent.assets.workspace_assets import promote_to_owner

    home, workspace = tmp_path / 'owner', tmp_path / 'workspace'
    workspace.mkdir()
    ScriptStore(home, workspace_root=workspace).save_script(descriptor(), 'pass\n', target_scope='workspace')
    assert not (workspace / '.agent/data/asset_evolution').exists()
    assert latest_version(home, 'script', 'demo') is None
    promote_to_owner('script', 'demo', workspace_root=workspace, owner_home=home)
    assert latest_version(home, 'script', 'demo') is not None, '晋升未写Owner版本'
    assert latest_version(home, 'script', 'demo')['version'] == 1


# LLM: 正式历史只能写独立data根；删除仍沿原store目录算法且保留不可变快照。
# 函数用途: 验证历史不污染资产目录及delete软标记。
def test_delete_retains_history_and_asset_directory_is_unchanged(tmp_path):
    store = ScriptStore(tmp_path)
    store.save_script(descriptor(), 'pass\n')
    assert {path.name for path in (tmp_path / 'scripts/demo').iterdir()} == {'main.py', 'script.json'}
    assert latest_version(tmp_path, 'script', 'demo') is not None, '缺少正式历史'
    assert store.delete_script('demo') is True
    index = json.loads((tmp_path / 'data/asset_evolution/versions/script/demo.json').read_text())
    assert index['deleted_at']
    assert get_version(tmp_path, 'script', 'demo', 1) is not None


# LLM: 旧集合仍走原_write，但只有明确Owner的两类资产被版本化。
# 函数用途: 全局admin保存不在其根生成Owner历史。
def test_global_admin_save_is_not_owner_history(tmp_path):
    store = ScriptStore.for_global_admin(tmp_path)
    store.save_script(descriptor(), 'pass\n')
    assert not (tmp_path / 'data/asset_evolution').exists()


# LLM: 一般运行摘要不是定义变更；不允许在私有spool元数据变化时产生新正式版本。
# 函数用途: 验证摘要fold与入口未变保存保持发布版本。
def test_run_summary_does_not_create_version(tmp_path):
    store = ScriptStore(tmp_path)
    store.save_script(descriptor(), 'pass\n')
    assert latest_version(tmp_path, 'script', 'demo') is not None
    store.record_run_summary('demo', 'succeeded', 1)
    assert latest_version(tmp_path, 'script', 'demo')['version'] == 1


# LLM: 原_write异常必须保持资产与版本不变，不能先写历史再失败提交。
# 函数用途: 反证提交前失败不会形成虚构正式版本。
def test_store_commit_failure_does_not_record_new_version(tmp_path, monkeypatch):
    store = ScriptStore(tmp_path)
    store.save_script(descriptor(), 'old\n')
    assert latest_version(tmp_path, 'script', 'demo') is not None
    original = store._put

    # LLM: 只拒绝新正文，原undo仍能恢复。
    # 函数用途: 在canonical提交前制造可恢复失败。
    def fail_new(asset_id, filename, content):
        if filename == 'main.py' and content == 'new\n':
            raise OSError('simulated I/O error')
        return original(asset_id, filename, content)

    monkeypatch.setattr(store, '_put', fail_new)
    with pytest.raises(OSError):
        store.save_script(replace(descriptor(), summary='new'), 'new\n')
    assert store.get_script('demo')['code'] == 'old\n'
    assert latest_version(tmp_path, 'script', 'demo')['version'] == 1


# LLM: 测试必须覆盖两种原始batch目标，Owner提交历史不能在整个batch回滚之前发表。
# 函数用途: 验证batch提交与workspace批次不会漏录或错误升版。
def test_owner_batch_records_versions_only_after_success(tmp_path):
    from agent_py_agent.agent.assets.workspace_assets import commit_asset_batch

    commit_asset_batch([{'kind': 'script', 'id': 'demo', 'descriptor': descriptor().to_dict(),
                         'code': 'pass\n'}], owner_home=tmp_path)
    assert latest_version(tmp_path, 'script', 'demo') is not None, 'batch未接版本钩子'


# LLM: 明确测试单提交接线，不以工具wrapper代替公共store入口。
# 函数用途: 保留原基座签名以守住W7保存合同。
def test_original_store_signatures_remain():
    import inspect

    assert list(inspect.signature(_AssetStore._locked).parameters) == ['self']
    assert list(inspect.signature(ScriptStore.save_script).parameters)[:3] == ['self', 'descriptor', 'code']


# LLM: 版本钩子自身的异常也发生在canonical提交之后；不能只防W1内部的IO异常。
# 函数用途: 反证提交后钩子异常不会让保存或删除失败。
@pytest.mark.parametrize('operation', ['save', 'delete'])
def test_hook_callback_failure_never_changes_commit_result(tmp_path, monkeypatch, operation):
    from agent_py_agent.agent.assets import version_hook

    store = ScriptStore(tmp_path)
    store.save_script(descriptor(), 'old\n')

    # LLM: 故障来自钩子调用边界，不能进入原事务undo。
    # 函数用途: 模拟导入/回调初始化异常。
    def fail_hook(store, payload, previous=None, updates=None):
        raise ImportError('simulated hook initialization error')

    monkeypatch.setattr(version_hook, 'record_committed' if operation == 'save' else 'record_deleted', fail_hook)
    with version_hook.version_operation() as state:
        if operation == 'save':
            saved = store.save_script(descriptor(), 'new\n')
            assert saved['code'] == 'new\n'
        else:
            assert store.delete_script('demo') is True
            assert store.get_script('demo') is None
        assert state['recording']['recorded'] is False


# LLM: legacy快照的执行身份同样可供W8精确查找，不从新内容推导旧引用。
# 函数用途: 验证旧脚本pre-image保留原执行引用。
def test_legacy_preimage_has_execution_reference(tmp_path):
    root = tmp_path / 'scripts/demo'
    root.mkdir(parents=True)
    payload = descriptor().to_dict() | {'entrypoint': 'main.py', 'interpreter': 'python3',
                                      'timeout_seconds': 120, 'revision': 4}
    (root / 'script.json').write_text(json.dumps(payload))
    (root / 'main.py').write_text('old\n')
    store = ScriptStore(tmp_path)
    previous = store.get_script('demo')['execution_definition_ref']
    store.save_script(descriptor(), 'new\n')
    assert get_version(tmp_path, 'script', 'demo', 1)['execution_definition_ref'] == previous


# ============================================================================
# Source: agent_py_agent/tests/test_v15_w5_analysis_gate.py
# ============================================================================

# LLM: 仅替代W6运行seam；工作流创建、依赖解析及账本均为真实实现。
# 函数用途: 构造携带结构化query_health的脚本结果。
def result(health):
    return ScriptExecutionResult('collect', True, 0, 1, 1, 2, {'value': 1}, '', '',
                                 source_check={'query_health': health})


# ============================================================================
# Source: agent_py_agent/tests/test_v15_w5_pinned_execution.py
# ============================================================================

# LLM: 目录枚举本身的FD每次以with关闭；测量仅覆盖本进程，不外推平台沙箱或真实服务。
# 函数用途: 统计当前进程的真实打开FD，供成功及拒绝路径前后对照。
def fd_count():
    with os.scandir('/proc/self/fd' if Path('/proc/self/fd').exists() else '/dev/fd') as entries:
        return sum(1 for _ in entries)


# LLM: 独立打开/关闭控制证明观察器对一个实际FD有响应，防止把常量计数当作零泄漏。
# 函数用途: 验证FD观察点自身有效。
def test_fd_observation_detects_open_and_close():
    before = fd_count()
    with open(os.devnull) as stream:
        assert stream.fileno() >= 0 and fd_count() == before + 1
    assert fd_count() == before
