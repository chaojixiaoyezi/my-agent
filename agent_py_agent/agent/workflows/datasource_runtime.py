"""脚本工作区、运行身份与子进程绑定；执行仍交原脚本沙箱。"""
from __future__ import annotations

import hashlib
import json
import math
import time
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

from ..assets.descriptor import (
    clean_json,
    execution_definition_ref,
)
from ..common.nofollow_fs import (
    append_text_beneath,
)

_SCRIPT_WORKSPACE = ContextVar('script_workspace', default=None)
_ASSET_IM_NOTIFIER = ContextVar('asset_im_notifier', default=None)
_SCRIPT_EXECUTION_RECORD = ContextVar('script_execution_record', default=None)


def script_execution_pin(script_id, row):
    """为已读取的脚本内容生成单次运行的身份，供原执行器核验。"""
    return {'script_id': script_id, 'revision': row.get('revision', 0),
        'code_sha256': hashlib.sha256(row['code'].encode('utf-8')).hexdigest(),
        'source_scope': row.get('source_scope', 'owner'),
        'execution_definition_ref': execution_definition_ref(row, kind='script')}


# LLM: 仅可信执行包装器绑定已验版本；副本按Owner/脚本/workspace隔离，用户子进程不继承宿主ContextVar。
# 函数用途: 让原runner的Store加载取得本次已核对的同份代码与合同。
@contextmanager
def bind_script_execution_record(owner_home, script_id, workspace_root, record, *, history_record=None):
    key = (Path(owner_home).absolute(), script_id, Path(workspace_root).resolve() if workspace_root else None)
    token = _SCRIPT_EXECUTION_RECORD.set((key, deepcopy(record), deepcopy(history_record)))
    try:
        yield
    finally:
        _SCRIPT_EXECUTION_RECORD.reset(token)


# LLM: 仅同调用栈的相同授权范围命中，返回独立副本；不把持久字段或模型输入当作快照授权。
# 函数用途: 给原ScriptStore加载器取得当前执行记录。
def script_execution_record(owner_home, script_id, workspace_root):
    current = _SCRIPT_EXECUTION_RECORD.get()
    key = (Path(owner_home).absolute(), script_id, Path(workspace_root).resolve() if workspace_root else None)
    return deepcopy(current[1]) if current and current[0] == key else None


# LLM: 历史身份只从同调用栈的可信绑定取得，不从脚本metadata或磁盘marker取得。
# 函数用途: 给原runner取得本次已解析的历史快照。
def script_history_record(owner_home, script_id, workspace_root):
    current = _SCRIPT_EXECUTION_RECORD.get()
    key = (Path(owner_home).absolute(), script_id, Path(workspace_root).resolve() if workspace_root else None)
    return deepcopy(current[2]) if current and current[0] == key and len(current) > 2 else None


# LLM: 只有可信调用方可绑定workspace，线程/异步上下文退出即恢复；不从脚本输入或持久投影取得路径权限。
# 函数用途: 给既有runner的Store读取传递同Owner的项目覆盖范围。
@contextmanager
def bind_script_workspace(owner_home, workspace_root):
    token = _SCRIPT_WORKSPACE.set((Path(owner_home).absolute(), workspace_root))
    try:
        yield
    finally:
        _SCRIPT_WORKSPACE.reset(token)


# LLM: 必须匹配原Owner，不能把一个Owner的项目环境传播给另一个Owner的Store。
# 函数用途: 读取当前脚本执行栈的可信项目范围。
def script_workspace_root(owner_home):
    current = _SCRIPT_WORKSPACE.get()
    return current[1] if current and current[0] == Path(owner_home).absolute() else None



# LLM: 通道回调由宿主原投递链注入，owner必须一致；不从通知正文、配置文件或脚本取得发送权限。
# 函数用途: 在本调用栈绑定可用IM outbox的入队回调，退出不保留通道句柄。
@contextmanager
def bind_asset_im_notifier(owner_home, notifier):
    token = _ASSET_IM_NOTIFIER.set((Path(owner_home).absolute(), notifier))
    try:
        yield
    finally:
        _ASSET_IM_NOTIFIER.reset(token)


# LLM: 本Owner固定nofollow账本先落盘；可用的宿主outbox回调仅入队，缺通道或失败不影响原业务；queued不冒称已送达。
# 函数用途: 记录资产通知，并尽力交给当前活跃IM通道。
def emit_asset_im_notification(owner_home: str | Path, *, event_type: str, title: str, message: str, payload: Mapping):
    notice = clean_json({'event_type': event_type, 'title': title, 'message': message,
                         'payload': dict(payload), 'created_at': datetime.now(timezone.utc).isoformat()})
    result = {'recorded': False, 'delivery_status': 'no_channel'}
    try:
        append_text_beneath(owner_home, ('workspace', 'runtime', 'notifications', 'im_alerts.jsonl'),
                            json.dumps(notice, ensure_ascii=False, allow_nan=False) + '\n')
        result['recorded'] = True
    except (OSError, ValueError):
        result['record_error'] = 'NOTIFICATION_STORE_UNAVAILABLE'
    binding = _ASSET_IM_NOTIFIER.get()
    if binding and binding[0] == Path(owner_home).absolute() and callable(binding[1]):
        try:
            sent = binding[1](notice)
            result['delivery_status'] = (sent if sent in ('queued', 'no_channel', 'unavailable')
                                         else ('queued' if sent is None or bool(sent) else 'unavailable'))
        except Exception:
            result['delivery_status'] = 'unavailable'
    return result


# 兼容任务文档中的大小写拼法，生产调用统一使用小写名称。
emit_Asset_im_notification = emit_asset_im_notification


# LLM: revision仅属于可变存储摘要；SHA与显式执行身份共同约束当前合同，不允许同代码的新合同冒充旧定义。
# 函数用途: 判断当前冻结记录是否满足执行身份，而不是比较摘要写回次数。
def _execution_pin_matches(script_id, record, expected):
    if expected is None:
        return True
    if not isinstance(expected, dict):
        return False
    actual = {'script_id': script_id,
              'code_sha256': hashlib.sha256(record['code'].encode('utf-8')).hexdigest(),
              'source_scope': record.get('source_scope', 'owner')}
    return (all(expected.get(key) == value for key, value in actual.items())
            and (not expected.get('execution_definition_ref')
                 or expected['execution_definition_ref'] == execution_definition_ref(record, kind='script')))


# LLM: 硬门失败零执行且保留明确机器码、合同与源状态，不伪造退出成功或调用模型恢复。
# 函数用途: 构造版本预检失败的标准脚本结果。
def _preflight_failure(script_id, record, code, check):
    from .models import ScriptExecutionResult
    stamp = time.time()
    return ScriptExecutionResult(script_id, False, None, 0, stamp, stamp, {}, '', code, code, True,
        {'script_id': script_id, 'error_code': code, 'io_contract': record.get('io_contract', {}),
         'source_check': check}, source_check=check, phase='preflight', effect_outcome='not_started')


# 旧版本仍受当前启停、网络、凭据和重试策略约束。
def _historical_execution_record(current, historical, code):
    from ..assets.descriptor import access_target_requires_network

    prior = {**historical.get('descriptor', {}), **historical}
    effective = deepcopy(current)
    for key in ('interpreter', 'io_contract'):
        if key in prior:
            effective[key] = deepcopy(prior[key])
    effective.update(code=code.decode('utf-8'), entrypoint=prior.get('entrypoint', 'main.py'),
        enabled=current.get('enabled', True) is not False and prior.get('enabled', True) is not False)
    effective['timeout_seconds'] = min(current.get('timeout_seconds', 120), prior.get('timeout_seconds', 120))
    current_targets = current.get('access_targets', [])
    old_targets = prior.get('access_targets', current_targets)
    targets = ([row for row in current_targets if row in old_targets] if current_targets and old_targets
               else current_targets or old_targets)
    effective['access_targets'] = deepcopy(targets)
    network = ((not current_targets or any(access_target_requires_network(row) for row in current_targets))
        and (not old_targets or any(access_target_requires_network(row) for row in old_targets))
        and (not (current_targets and old_targets) or any(access_target_requires_network(row) for row in targets)))
    if 'credential_refs' in prior:
        refs = {row['credential_ref'] for row in prior['credential_refs']}
        effective['credential_refs'] = [row for row in current.get('credential_refs', []) if row['credential_ref'] in refs]
    current_metadata, prior_metadata = current.get('metadata'), prior.get('metadata')
    current_metadata = current_metadata if isinstance(current_metadata, dict) else {}
    prior_metadata = prior_metadata if isinstance(prior_metadata, dict) else {}
    current_policy = current_metadata.get('retry_policy', {})
    prior_policy = prior_metadata.get('retry_policy', {})
    current_policy = current_policy if isinstance(current_policy, dict) else {}
    prior_policy = prior_policy if isinstance(prior_policy, dict) else {}
    effective['metadata'] = {**current_metadata, 'retry_policy': {**current_policy,
        'idempotent': current_policy.get('idempotent') is True and prior_policy.get('idempotent') is True}}
    return effective, network


# LLM: 无版本旧pin的ref不含重试metadata；修订不一致仅撤回无法证明的重试许可，不决定代码身份或阻止首次执行。
# 函数用途: 对缺少准确版本的旧调用失败收窄幂等许可，不改变canonical记录或增加历史扫描。
def _restrict_legacy_retry(record, expected, storage_revision):
    revision = expected.get('revision')
    if 'version' in expected or type(revision) is int and revision == storage_revision:
        return record
    metadata = record.get('metadata')
    policy = metadata.get('retry_policy') if isinstance(metadata, dict) else None
    if not isinstance(policy, dict) or policy.get('idempotent') is not True:
        return record
    effective = deepcopy(record)
    effective['metadata']['retry_policy']['idempotent'] = False
    return effective


# LLM: 明确编号总沿完整历史合同；无编号当前pin忽略摘要revision但不能借用未证明的重试许可，历史权限与当前求交。
# 函数用途: 解析冻结pin为当前快照或受限的历史执行快照。
def _resolve_execution_pin(owner_home, script_id, record, expected):
    from .pinned_definitions import script_snapshot

    missing = {'mode': 'missing', 'reason': 'history_blob_missing'}
    if expected is None:
        return record, None, {'mode': 'current'}, None
    if (not isinstance(expected, dict) or not isinstance(expected.get('code_sha256'), str)
            or expected.get('script_id', script_id) != script_id
            or expected.get('source_scope', record.get('source_scope', 'owner')) != record.get('source_scope', 'owner')):
        return None, None, missing, None
    matches = _execution_pin_matches(script_id, record, expected)
    if matches and 'version' not in expected:
        return _restrict_legacy_retry(record, expected, record.get('revision')), None, {'mode': 'current'}, None
    try:
        history, payload, code = script_snapshot(owner_home, {**expected, 'script_id': script_id})
        effective, network = _historical_execution_record(record, payload, code)
        effective = _restrict_legacy_retry(effective, expected, history.get('storage_revision'))
        return effective, history, {'mode': 'history', 'version': history['version'],
            'code_sha256': history['code_sha256']}, network
    except (OSError, ValueError, TypeError, KeyError):
        return None, None, missing, None


# LLM: 时限从接缝入口开始，非法时限仍交原runner返回其原配置错误，不新增解释路径。
# 函数用途: 取得包含预检的整步截止时间。
def _script_deadline(record, options, started):
    try:
        timeout = float(options.get('timeout_seconds', record.get('timeout_seconds') or 30))
    except (ValueError, TypeError, OverflowError):
        return None
    return started + timeout if math.isfinite(timeout) and 0 < timeout <= 3600 else None


# LLM: 历史代码保持当前授权上限；仅预期pin的版本/修订要求合法存储身份，旧记录默认revision=0不作拒绝依据。
# 函数用途: 校验版本后仅运行一次，不根据脚本输出重放。
def run_bound_script(
    owner_home, script_id, inputs=None, *, runner=None, workspace_root=None, expected_script_pin=None,
    timeout_seconds=None, network_access=None, options=None,
):
    from .script_runner import ScriptRunner, _EntrypointMissing, load_script

    started = time.monotonic()
    bound = script_execution_record(owner_home, script_id, workspace_root)
    if (expected_script_pin is not None and bound is not None
            and (expected_script_pin.get('revision') or 'version' in expected_script_pin)
            and (type(bound.get('revision')) is not int or bound['revision'] < 1)):
        resolution = {'mode': 'missing', 'reason': 'history_blob_missing'}
        return _preflight_failure(script_id, {}, 'SCRIPT_REVISION_DRIFT', {'pin_resolution': resolution})
    run_opts = dict(options or {})
    for key, val in (('timeout_seconds', timeout_seconds), ('network_access', network_access)):
        if val is not None:
            run_opts[key] = val
    with bind_script_workspace(owner_home, workspace_root):
        try:
            record = load_script(owner_home, script_id)[1]
        except _EntrypointMissing:
            code = 'SCRIPT_REVISION_DRIFT' if expected_script_pin and expected_script_pin.get('code_sha256') else 'ENTRYPOINT_MISSING'
            resolution = {'mode': 'missing', 'reason': 'history_blob_missing'}
            return _preflight_failure(script_id, {}, code, {'pin_resolution': resolution})
        current = record
        record, history, resolution, historical_network = _resolve_execution_pin(owner_home, script_id, record, expected_script_pin)
        check = {'pin_resolution': resolution}
        if record is None:
            return _preflight_failure(script_id, current, 'SCRIPT_REVISION_DRIFT', check)
        if historical_network is False:
            run_opts['network_access'] = False
        deadline = _script_deadline(record, run_opts, started)
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _preflight_failure(script_id, record, 'SCRIPT_TIMEOUT', check)
            run_opts['timeout_seconds'] = remaining
        runner = runner or ScriptRunner(owner_home, workspace_root=workspace_root)
        with bind_script_execution_record(owner_home, script_id, workspace_root, record, history_record=history):
            result = runner.run_script(script_id, inputs, **run_opts)
        if isinstance(result, dict):
            return {**result, 'source_check': check}
        if resolution.get('mode') == 'history' and result.error_code == 'SCRIPT_REVISION_DRIFT':
            check = {'pin_resolution': {'mode': 'missing', 'reason': 'history_blob_missing'}}
        result.source_check = check
        return result


def sdk_preload_bootstrap():
    """只读宿主指定的SDK包，不为Python包定位开放其父目录。"""
    return ('import runpy,sys,importlib.util as u;'
        'p=sys.argv.pop(1)+"/agent_py_agent";'
        's=u.spec_from_file_location("agent_py_agent",p+"/__init__.py",submodule_search_locations=[p]);'
        'm=u.module_from_spec(s);sys.modules["agent_py_agent"]=m;s.loader.exec_module(m);'
        'import agent_py_agent.agent.workflows.runtime_sdk;')
