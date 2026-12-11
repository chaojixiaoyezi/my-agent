"""通过 schedule 撤销监控逻辑，保留提交代次、来源授权与运行状态。"""
import json

import pytest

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
    repo.update_job(job['job_id'], patch={'prompt': job['prompt']}, expected_version=repo.get_job(job['job_id'])['version'])
    restored = revert(case)
    assert restored['description'] == '原始描述' and restored['description_revision'] == edited['description_revision'] + 1
    assert len(pending_attention_notices(repo.get_job(job['job_id']))) == 2
    assert revert(case)['description'] == '备用说明'
