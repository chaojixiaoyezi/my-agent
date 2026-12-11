"""通过 schedule 撤销监控逻辑，保留提交代次、来源授权与运行状态。"""
import json

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.scheduler.monitor_attention import pending_attention_notices
from agent_py_agent.agent.scheduler.monitor_state import (
    monitor_logic_projection,
    read_description_block,
)
from agent_py_agent.tests.test_monitor_change_notice import edit, monitor_owner_case  # noqa: F401


def revert(case, **options):
    result = case.tool.execute({'action': 'revert', 'job_id': case.job['job_id'], **options})
    assert result.ok, result.output
    return json.loads(result.output)['job']


def test_no_history_then_first_cand8_edit_can_be_reverted(notice_case):
    case = notice_case
    repo, old = case.agent.scheduler_repository, case.job
    before = repo.store_path.read_bytes()
    result = case.tool.execute({'action': 'revert', 'job_id': old['job_id']})
    assert not result.ok and result.error_code == 'SCHEDULER_NO_EARLIER_CHANGE' and result.effect_outcome == 'not_started'
    assert json.loads(result.output)['error'] == '这个监控没有更早的逻辑修改可以恢复。'
    assert repo.store_path.read_bytes() == before
    original_description = read_description_block(repo.root, old['job_id'])['text']
    edited = edit(case, 'update', prompt='改用备用路径', description='备用路径说明')
    # 中间只改描述或暂停：撤销仍指向最近的逻辑变更。
    edit(case, 'update', description='补充备用路径说明')
    edit(case, 'pause')
    restored = revert(case)
    assert restored['description'] == original_description and restored['status'] == 'paused'
    assert restored['description_revision'] == edited['description_revision'] + 2
    actual = repo.get_job(old['job_id'])
    assert monitor_logic_projection(actual) == monitor_logic_projection(old)
    notices = pending_attention_notices(actual)
    assert len(notices) == 2 and len({item['notice_id'] for item in notices}) == 2
    assert original_description in notices[-1]['text']
    redone = revert(case)
    assert redone['description'] == '补充备用路径说明' and redone['prompt'] == '改用备用路径'
    assert len(pending_attention_notices(repo.get_job(old['job_id']))) == 3


def test_revert_rules_uses_and_single_job_shape(notice_case):
    case = notice_case
    repo, old = case.agent.scheduler_repository, case.job
    uses = [{'kind': 'workflow', 'id': 'fixture_flow'}]
    rules = [{'id': i, 'name': i, 'prompt': i, 'schedule': {'kind': 'every', 'every_seconds': 300, 'anchor_at': 1000},
              'use_llm': True, 'uses': uses} for i in ('first', 'second')]
    edit(case, 'update', rules=rules, uses=uses, description='两条规则')
    compound = repo.get_job(old['job_id'])
    edit(case, 'update', rules=[{**rules[0], 'uses': [], 'prompt': '修改规则'}], uses=[], description='一条规则')
    assert revert(case)['description'] == '两条规则'
    restored = repo.get_job(old['job_id'])
    assert monitor_logic_projection(restored) == monitor_logic_projection(compound)
    assert [r['name'] for r in restored['rules']] == ['first', 'second']


def test_revert_first_rules_back_to_single_then_redo(notice_case):
    case = notice_case
    repo, old = case.agent.scheduler_repository, case.job
    rules = [{'id': 'rule1', 'name': '合成步骤', 'use_llm': True, 'prompt': '轮询备用端',
              'schedule': {'kind': 'every', 'every_seconds': 600, 'anchor_at': 1000}}]
    edit(case, 'update', rules=rules, description='改为复合规则')
    compound = repo.get_job(old['job_id'])
    assert revert(case)['description'] == '原始描述'
    single = repo.get_job(old['job_id'])
    assert 'rules' not in single and monitor_logic_projection(single) == monitor_logic_projection(old)
    assert revert(case)['description'] == '改为复合规则'
    assert monitor_logic_projection(repo.get_job(old['job_id'])) == monitor_logic_projection(compound)


def test_revert_to_single_when_rule1_disabled_reschedules(notice_case):
    case = notice_case
    repo, old = case.agent.scheduler_repository, case.job
    # rule1 沿用原单任务的周期（迁入复合时的形态），再被停用。
    rules = [{'id': 'rule1', 'name': '原规则', 'use_llm': True, 'prompt': '原提示', 'schedule': old['schedule'], 'enabled': False},
             {'id': 'rule2', 'name': '新规则', 'use_llm': True, 'prompt': '新提示',
              'schedule': {'kind': 'every', 'every_seconds': 300, 'anchor_at': 1000}}]
    edit(case, 'update', rules=rules, description='改为复合规则且停用原规则')
    revert(case)
    single = repo.get_job(old['job_id'])
    assert 'rules' not in single and single['status'] == 'active'
    assert float(single['next_run_at']) > 0


def test_revert_target_resolves_current_asset(notice_case, tmp_path):
    case = notice_case
    store = ScriptStore(case.agent.home_paths.owner_home_dir, workspace_root=tmp_path)
    descriptor = AssetDescriptor(id='notice_script', kind='script', name='合成脚本')
    store.save_script(descriptor, 'print(1)')
    ref = {'kind': 'script', 'asset_id': descriptor.id, 'input_ref': {'inputs': {'flag': True}}}
    bound = edit(case, 'update', execution_target=ref, description='使用合成脚本')
    edit(case, 'update', execution_target=None, description='使用提示词')
    store.save_script(descriptor, 'print(2)', expected_revision=store.get_script(descriptor.id)['revision'])
    target = revert(case)['execution_target']
    assert {key: target[key] for key in ref} == ref
    assert target.get('execution_definition_ref') != bound['execution_target'].get('execution_definition_ref') or not target.get('execution_definition_ref')
    assert store.get_script(descriptor.id)['code'] == 'print(2)'


def test_snapshot_window_and_failed_store_commit(notice_case, monkeypatch):
    from agent_py_agent.agent.scheduler.monitor_state import MonitorAssetChange

    case = notice_case
    repo, key = case.agent.scheduler_repository, case.job['job_id']
    undo = repo.root / 'descriptions' / (key + '.json.undo')
    assert not undo.exists()
    for index in range(4):
        edit(case, 'update', prompt=f'巡检 {index}', description=f'说明 {index}')
    snapshots = json.loads(undo.read_bytes())['snapshots']
    assert [row['description']['text'] for row in snapshots] == ['说明 0', '说明 1', '说明 2']
    with monkeypatch.context() as fault:
        def reject(*args, **kwargs):
            raise OSError('fixture: store commit interrupted')
        fault.setattr(repo, '_write_store_unlocked', reject)
        with pytest.raises(OSError, match='interrupted'):
            repo.update_job(key, patch={'prompt': '未提交'}, expected_version=repo.get_job(key)['version'],
                            asset_change=MonitorAssetChange(description='未提交的说明', require_description=True))
    assert len(pending_attention_notices(repo.get_job(key))) == 4
    edit(case, 'update', prompt='下一次真实提交', description='已提交的说明')
    assert revert(case)['description'] == '说明 3'
    assert len(json.loads(undo.read_bytes())['snapshots']) == 3


def test_revert_writes_revision_when_projected_logic_already_matches(notice_case):
    case = notice_case
    repo, job = case.agent.scheduler_repository, case.job
    edited = edit(case, 'update', prompt='备用检查', description='备用说明')
    # 已有宿主仓库入口也能改定义。原值已相等时仍要记下这次显式撤销。
    repo.update_job(job['job_id'], patch={'prompt': job['prompt']}, expected_version=edited['version'])
    restored = revert(case)
    assert restored['description'] == '原始描述' and restored['description_revision'] == edited['description_revision'] + 1
    assert len(pending_attention_notices(repo.get_job(job['job_id']))) == 2
    assert revert(case)['description'] == '备用说明'


def test_revert_restores_rule_names_changed_with_the_logic(notice_case):
    case = notice_case
    repo = case.agent.scheduler_repository
    schedule = {'kind': 'every', 'every_seconds': 300, 'anchor_at': 1000}
    edit(case, 'update', rules=[{'id': 'rule1', 'name': '只查 ERROR', 'prompt': '查 ERROR', 'schedule': schedule, 'use_llm': True}],
         description='只查 ERROR')
    edit(case, 'update', rules=[{'id': 'rule1', 'name': 'ERROR 加 WARN 数量', 'prompt': '查 ERROR 和 WARN', 'schedule': schedule,
                                 'use_llm': True}], description='查 ERROR 和 WARN')
    revert(case)
    assert [rule['name'] for rule in repo.get_job(case.job['job_id'])['rules']] == ['只查 ERROR']
