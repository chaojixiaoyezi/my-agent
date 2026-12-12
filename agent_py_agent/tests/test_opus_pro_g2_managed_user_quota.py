# LLM: 真实临时owner目录、真实配额账本与回环HTTP；只在异常边界注入故障，不读真实home或秘密。
# 模块用途: 覆盖有限配额普通用户建空间(N03)与托管用户/业务/兼容入口/资产投递的错误透明度(R17/R12/R07/O03)。
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.common.nofollow_fs import write_bytes_atomic_beneath
from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.user_space.owner_quota import (
    LocalUserQuotaLimits,
    OwnerQuotaChange,
    OwnerQuotaUnavailable,
    owner_quota_enforcer_from_policy,
    reconcile_owner_quota_slice,
    seed_local_user_quota,
)
from agent_py_agent.tests.test_gap_w1_wire_roundtrip import (
    wire,  # noqa: F401  (OpenAI兼容回环fixture)
)

# 活跃普通用户目录的文件数：超过前台128项全新计数，准入只能沿逐目录基线核验（N03的实际触发面）。
_ACTIVE_USER_FILES = 160


# LLM: 只按原seed合同写quota.json，再铺普通工作区文件模拟活跃用户；不绕过配额账本。
# 函数用途: 创建一个有限配额的普通本地用户owner目录。
def _finite_user(tmp_path, owner_id='u1'):
    owner = tmp_path / 'owners' / 'local' / owner_id
    owner.mkdir(parents=True)
    seed_local_user_quota(tmp_path, owner, LocalUserQuotaLimits(max_disk_mb=1024))
    for index in range(_ACTIVE_USER_FILES):
        folder = owner / 'workspace' / f'notes-{index // 16:02d}'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f'note-{index:03d}.md').write_text('draft\n')
    return owner


# 函数用途: 用原对账入口把owner配额账推进到一轮完整对账。
def _reconcile(owner):
    for _ in range(64):
        if reconcile_owner_quota_slice(owner, max_entries=4096, max_ms=5000)['complete']:
            return
    pytest.fail('owner quota reconciliation did not complete')


# 函数用途: 读取owner配额账本供断言。
def _ledger(owner):
    return json.loads((owner / '.owner-quota-ledger.json').read_text())


# LLM: 与调度器仓库相同，宿主写入先在owner配额准入内声明再原子替换。
# 函数用途: 在data/scheduler下做一次已声明的宿主写入。
def _declared_scheduler_write(owner):
    data = b'{"jobs": []}\n'
    with owner_quota_enforcer_from_policy(owner).admission() as admission:
        admission.check([OwnerQuotaChange(owner / 'data' / 'scheduler' / 'jobs.json', final_size=len(data))])
        write_bytes_atomic_beneath(owner, ('data', 'scheduler', 'jobs.json'), data)




# 函数用途: 经领域统一入口执行一次spaces.create。
def _create(service, actor, name, key):
    return service.call('spaces.create', {'name': name}, actor=actor, idempotency_key=key)














# LLM: O03：资产投递通用兜底保留原异常的结构化reason_code，模型才能区分配额对账未完成等暂态原因。
# 函数用途: 验证asset_delivery异常的error_details含reason_code。
def test_asset_delivery_generic_failure_keeps_reason_code(tmp_path, monkeypatch):
    from agent_py_agent.agent.tooling import asset_delivery_tool

    def pending(_service, _owner_id, _params):
        raise OwnerQuotaUnavailable('owner usage reconciliation pending; growth refused',
                                    reason_code='reconciliation_pending')

    monkeypatch.setattr(asset_delivery_tool, 'dispatch_delivery_action', pending)
    tool = asset_delivery_tool.AssetDeliveryTool(tmp_path / 'home', 'local/caller')
    result = tool.execute({'action': 'send', 'recipient_owner_id': 'local/target',
                           'asset_kind': 'script', 'asset_id': 'demo'})

    assert not result.ok and result.error_code == 'ASSET_DELIVERY_FAILED'
    details = result.result_envelope['error_details']
    assert details['reason_code'] == 'reconciliation_pending'
    assert details['exception_type'] == 'OwnerQuotaUnavailable' and details['action'] == 'send'
