"""监控绑定目标读取。"""
from copy import deepcopy
from pathlib import Path

from ..assets.monitor_adapter import _read_object


def resolve_monitor_target(owner_home, monitor_id, target):
    """只读取匹配的绑定，保留本轮输入并选择实际目标的资产身份。"""
    binding = _read_object(Path(owner_home), ('data', 'monitors', str(monitor_id) + '.json'))
    metadata = binding.get('metadata') if isinstance(binding, dict) else None
    if not isinstance(metadata, dict) or not isinstance(metadata.get('base_target'), dict):
        return deepcopy(target)
    base = metadata['base_target']
    execution = metadata.get('execution_target') or base
    if not isinstance(execution, dict):
        return deepcopy(target)
    identity = (target.get('kind'), target.get('asset_id'))
    if identity not in ((base.get('kind'), base.get('asset_id')), (execution.get('kind'), execution.get('asset_id'))):
        return deepcopy(target)
    if execution.get('kind') != identity[0] or not execution.get('asset_id'):
        return deepcopy(target)
    if execution['asset_id'] == identity[1]:
        return deepcopy(target)
    return {**deepcopy(target), 'asset_id': execution['asset_id'], 'execution_definition_ref': None}


# 函数用途: 只读解析本轮实际执行的工作流资产编号（含追加步骤的 monitor-<job_id> 组合流程），不推进绑定版本、不取写锁。
def resolved_monitor_workflow_id(owner_home, monitor_id, target) -> str:
    if not isinstance(target, dict) or target.get('kind') != 'workflow':
        return ''
    asset_id = str(target.get('asset_id') or '')
    if not monitor_id or not owner_home:
        return asset_id
    try:
        resolved = resolve_monitor_target(owner_home, monitor_id, target)
    except (OSError, ValueError, TypeError):
        return asset_id
    return str(resolved.get('asset_id') or asset_id)

