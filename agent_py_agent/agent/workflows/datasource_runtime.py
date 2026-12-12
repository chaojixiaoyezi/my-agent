"""冻结数据源授权、查询健康回执与历史pin解析；执行仍交原脚本沙箱。"""
# LLM: 仅冻结合同可绑定；debug的record_summary=False禁止源通知写账，其它SDK权限和进程沙箱不变。
# 模块用途: 归一声明、创建只读签名清单并固定本次运行的数据源权限快照。
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict, fields
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from types import MappingProxyType

from ..assets import safe_asset_id
from ..assets.datasource_store import DatasourceStore, secret_values
from ..assets.descriptor import (
    AssetDescriptor,
    DataSourceSpec,
    clean_json,
    execution_definition_ref,
)
from ..assets.source_manifest import load_manifest, should_emit_alert
from ..common.log_redaction import credential_echo_variants
from ..common.nofollow_fs import (
    append_text_beneath,
    open_readonly_file_beneath,
    read_text_beneath,
    unlink_file_beneath,
    write_text_atomic_beneath,
)
from ..concurrency.retry import jittered_backoff

_RUNTIME_BINDINGS = ContextVar('datasource_runtime_bindings', default=None)
MANIFEST_ENV = 'MY_AGENT_DATASOURCE_RUNTIME_MANIFEST'
MANIFEST_SECRET_ENV = 'MY_AGENT_DATASOURCE_RUNTIME_SECRET'
_FROZEN_MANIFEST = None
_SCRIPT_WORKSPACE = ContextVar('script_workspace', default=None)
_ASSET_IM_NOTIFIER = ContextVar('asset_im_notifier', default=None)
_SCRIPT_EXECUTION_RECORD = ContextVar('script_execution_record', default=None)
_SOURCE_CHECK_TIMESTAMPS = OrderedDict()
_SOURCE_CHECK_TIMESTAMP_LOCK = RLock()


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


# LLM: 展示字段不属于AssetDescriptor；只取权威字段并复用严格模型，不持久化源检查结果。
# 函数用途: 从完整脚本记录或描述符取得统一源声明。
def _script_descriptor(record):
    if isinstance(record, AssetDescriptor):
        return record.to_dict()
    record = record.get('descriptor', record)
    names = {item.name for item in fields(AssetDescriptor)}
    return AssetDescriptor.from_dict({key: value for key, value in record.items() if key in names}).to_dict()


# LLM: 名称只投影声明/已登记安全options，不参与权限；显式绑定名优先，用于发现同ID连接换源。
# 函数用途: 构造固定三字段源绑定。
def _source_binding(source_id, scope):
    return {'source_id': source_id, **{key: value if isinstance(value := scope.get(key), str) else ''
            for key in ('device_name', 'log_source_name')}}


# LLM: 无enabled顶层字段的旧连接采用options.enabled；不改变原DatasourceConnectionSpec契约。
# 函数用途: 读取已登记连接是否被明确停用。
def _source_enabled(row):
    return row.get('enabled', row.get('options', {}).get('enabled', True)) is not False


# LLM: 文件检查不越出原Owner/workspace，nofollow持FD取大小；SQL仅原声明查询且强制read合同，不做网络探测。
# 函数用途: 检查一个已登记源是否缺失或在本次有界查询中为空。
def _source_content_status(owner_home, store, source, row, workspace_root):
    from ..assets.datasource_store import database_path
    from .runtime_sdk import query_sql

    scope, options = source['query_scope'], row.get('options', {})
    path = options.get('path') or options.get('file_path') or row.get('database_path')
    try:
        if path and path != ':memory:':
            path = database_path(path, owner_home, workspace_root)
            root = next(root for root in (Path(owner_home).absolute(), *([Path(workspace_root).absolute()] if workspace_root else []))
                        if path.is_relative_to(root))
            fd = open_readonly_file_beneath(root, path.relative_to(root).parts)
            try:
                if os.fstat(fd).st_size == 0:
                    return 'empty_sources'
            finally:
                os.close(fd)
        sql = scope.get('query') or scope.get('sql')
        if sql and row['kind'] == 'sqlite':
            declared = [DataSourceSpec(source['source_id'], source['system'], query_scope={'access': 'read'})]
            with bind_runtime_datasources(store, declared, workspace_root=workspace_root):
                if not query_sql(source['source_id'], sql, scope.get('params')):
                    return 'empty_sources'
    except Exception:
        return 'missing_sources'
    return ''


# LLM: 仅缓存展示时间不缓存健康状态，Owner/workspace/版本/声明隔离且有界；显式检查刷新，同一状态的读取稳定。
# 函数用途: 为本次实际检查结果补充稳定或显式刷新的时间戳。
def _stamp_source_check(owner_home, descriptor, bindings, check, workspace_root, refresh):
    key = (str(Path(owner_home).resolve()), str(Path(workspace_root).resolve()) if workspace_root else '',
           descriptor['id'], descriptor.get('revision'), hashlib.sha256(_canonical(descriptor['data_sources'])).digest())
    state = _canonical([bindings, check])
    with _SOURCE_CHECK_TIMESTAMP_LOCK:
        previous = _SOURCE_CHECK_TIMESTAMPS.pop(key, None)
        stamp = previous[1] if not refresh and previous and previous[0] == state else datetime.now(timezone.utc).isoformat()
        _SOURCE_CHECK_TIMESTAMPS[key] = (state, stamp)
        while len(_SOURCE_CHECK_TIMESTAMPS) > 512:
            _SOURCE_CHECK_TIMESTAMPS.popitem(last=False)
    check['checked_at'] = stamp
    return bindings, check


def _source_reachable_in_scope(owner_home, row, workspace_root) -> bool:
    from ..assets.datasource_store import database_path

    options = row.get('options', {})
    path = options.get('path') or options.get('file_path') or row.get('database_path')
    if not path or path == ':memory:':
        return True
    try:
        database_path(path, owner_home, workspace_root)
    except (OSError, ValueError):
        return False
    return True


# LLM: 每次只读检查真实连接/内容；仅空连接目录的非空被动参数兼容旧脚本，不授予SDK权限；缺失优先于空源和新增。
# 函数用途: 比较脚本冻结绑定和当前连接，不执行脚本；普通读回可保持展示时间稳定。
def evaluate_script_source_check(owner_home: str | Path, record_or_descriptor: Mapping | AssetDescriptor, *, workspace_root=None, refresh_timestamp=True):
    descriptor = _script_descriptor(record_or_descriptor)
    sources = descriptor['data_sources']
    check = {'status': 'not_applicable' if not sources else 'ok', 'added_sources': [],
             'missing_sources': [], 'empty_sources': []}
    if not sources:
        return _stamp_source_check(owner_home, descriptor, [], check, workspace_root, refresh_timestamp)
    store = DatasourceStore(owner_home)
    # 当前Store总是包含全部登记连接，停用状态由options投影，不传尚不存在的include_disabled参数。
    rows = store.list_datasources(workspace_root=workspace_root)
    by_id, bindings = {row['datasource_id']: row for row in rows}, []
    for source in sources:
        row = by_id.get(source['source_id'])
        binding = _source_binding(source['source_id'], {**(row or {}).get('options', {}), **source['query_scope']})
        bindings.append(binding)
        scope = source.get('query_scope')
        if (row is None and not rows and isinstance(scope, dict) and scope
                and not any(key in scope for key in ('device_name', 'log_source_name', 'path', 'file_path',
                    'database_path', 'query', 'sql', 'access'))
                and not source.get('device_name') and not source.get('log_source_name')):
            continue
        changed = row and any(binding[key] and binding[key] != row.get('options', {}).get(key, '')
                              for key in ('device_name', 'log_source_name') if key in row.get('options', {}))
        issue = ('missing_sources' if row is None or not _source_enabled(row) or changed else
                 _source_content_status(owner_home, store, source, row, workspace_root))
        if issue:
            check[issue].append(binding)
    bound = {item['source_id'] for item in bindings}
    systems, devices = {source['system'] for source in sources}, {row['device_name'] for row in bindings if row['device_name']}
    for row in rows:
        options = row.get('options', {})
        if (row['datasource_id'] not in bound and _source_enabled(row)
                and (options.get('system', row['kind']) in systems or options.get('device_name') in devices)
                and _source_reachable_in_scope(owner_home, row, workspace_root)):
            check['added_sources'].append(_source_binding(row['datasource_id'], options))
    check['status'] = next((status for key, status in (('missing_sources', 'source_missing'),
        ('empty_sources', 'source_empty'), ('added_sources', 'source_added')) if check[key]), 'ok')
    return _stamp_source_check(owner_home, descriptor, bindings, check, workspace_root, refresh_timestamp)


# LLM: 派生字段不写回或授权；默认稳定展示时间，显式check_sources刷新，实际源健康每次重查。
# 函数用途: 给所有脚本统一投影展示字段及源差异。
def project_script_asset_fields(owner_home: str | Path, record: Mapping, *, workspace_root=None, refresh_timestamp=False):
    descriptor = _script_descriptor(record)
    bindings, check = evaluate_script_source_check(owner_home, descriptor, workspace_root=workspace_root, refresh_timestamp=refresh_timestamp)
    return {'script_name': descriptor['name'], 'summary': descriptor['summary'], 'source_bindings': bindings,
            'source_check': check, **{key: ', '.join(dict.fromkeys(row[key] for row in bindings if row[key]))
                                     for key in ('device_name', 'log_source_name')}}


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
# 函数用途: 记录源差异或工作流断点通知，并尽力交给当前活跃IM通道。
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


# LLM: 显式空列表/被动dict清除本次预检声明，非空列表补充检查；原SDK仍使用原授权合同，覆盖不持久化。
# 函数用途: 按本次有效覆盖检查源健康，不复用旧展示结果。
def _execution_source_check(owner_home, record, overrides, workspace_root):
    if overrides is None or not isinstance(overrides, (dict, list, tuple)):
        return evaluate_script_source_check(owner_home, record, workspace_root=workspace_root)[1]
    descriptor = _script_descriptor(record)
    sources = {} if not overrides or isinstance(overrides, dict) else {source['source_id']: source for source in descriptor['data_sources']}
    for value in (() if isinstance(overrides, dict) else overrides):
        source = DataSourceSpec.from_dict(value).to_dict()
        sources[source['source_id']] = source
    descriptor['data_sources'] = list(sources.values())
    return evaluate_script_source_check(owner_home, descriptor, workspace_root=workspace_root)[1]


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
# 函数用途: 构造源或版本预检失败的标准脚本结果。
def _preflight_failure(script_id, record, code, check):
    from .models import ScriptExecutionResult
    stamp = time.time()
    return ScriptExecutionResult(script_id, False, None, 0, stamp, stamp, {}, '', code, code, True,
        {'script_id': script_id, 'error_code': code, 'io_contract': record.get('io_contract', {}),
         'source_check': check}, source_check=check, phase='preflight', effect_outcome='not_started')


# LLM: 求交前复用原SDK严格校验；冲突身份、重复行或非法等级不能在重建时被洗成授权。
# 函数用途: 取得已验证的当前或历史源权限索引。
def _permission_sources(record):
    contract = record.get('access_contract')
    if contract is not None and not isinstance(contract, dict):
        raise ValueError('DATASOURCE_INVALID_CONTRACT')
    values = contract.get('data_sources', []) if contract is not None else record.get('data_sources', [])
    try:
        permissions = declared_datasources(values)
    except (AttributeError, TypeError) as exc:
        raise ValueError('DATASOURCE_INVALID_CONTRACT') from exc
    return {identity: {'access': access} for identity, access in permissions.items()}


# LLM: 两侧必须已经由原SDK校验并归一；read_write必须由两个快照同时声明。
# 函数用途: 计算单源的最小共同访问等级。
def _common_access(current, historical):
    return 'read_write' if current['access'] == historical['access'] == 'read_write' else 'read'


# LLM: 查询语义来自历史；当前停用、沙箱、凭据及源访问等级仍是上限，不加载旧秘密。
# 函数用途: 将已验证的历史代码和执行定义合入当前最小权限快照。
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
    current_sources, prior_sources = _permission_sources(current), _permission_sources(prior)
    allowed = current_sources.keys() & prior_sources.keys()
    effective['data_sources'] = [{**row, 'query_scope': {**row.get('query_scope', {}),
        'access': _common_access(current_sources[row['source_id']], prior_sources[row['source_id']])}}
        for row in prior.get('data_sources', []) if row['source_id'] in allowed]
    if 'access_contract' in current or 'access_contract' in prior:
        effective['access_contract'] = {**(current.get('access_contract') or {}), 'data_sources': [
            {'id': identity, 'access': _common_access(current_sources[identity], prior_sources[identity])}
            for identity in sorted(allowed)]}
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


# LLM: 仅多源且有实际可用源的manifest脚本可以降级；原SDK权限和单源硬门不变。
# 函数用途: 判断当前预检是否允许隔离部分失败来源。
def _partial_source_mode(record, check, manifest):
    declared = {row['source_id'] for row in record.get('data_sources', [])}
    unavailable = {row['source_id'] for key in ('missing_sources', 'empty_sources') for row in check.get(key, [])}
    return manifest is not None and len(declared) >= 2 and bool(declared - unavailable)


# LLM: 字典替身与原dataclass共用字段读取，不改变真实runner接口。
# 函数用途: 读取一次脚本结果的结构化字段。
def _result_field(result, name, default=None):
    return result.get(name, default) if isinstance(result, dict) else getattr(result, name, default)


# LLM: receipt永远保留红灯；debug零落盘，健康账IO失败仅影响去重，发送仍走原宿主出口。
# 函数用途: 尽力发送当前Owner的有界红灯通知。
def _emit_query_alerts(owner_home, source_system, health, *, now):
    for alert in health['auth_alerts']:
        try:
            emit = should_emit_alert(owner_home, source_system, alert['source_id'], alert['credential_ref'], now=now)
        except (OSError, ValueError, TypeError):
            emit = True
        if emit:
            emit_asset_im_notification(owner_home, event_type='AUTH_OR_ENDPOINT_EXPIRED',
                title='数据源需要处理', message=alert['source_id'] + ': AUTH_OR_ENDPOINT_EXPIRED', payload=alert)


# LLM: 预检已证明缺失的源不能被脚本自报ok覆盖；只投影有界副本，不改原输出。
# 函数用途: 将已知缺失来源叠加到健康裁决输入。
def _preflight_source_report(source_report, check, *, max_sources=64):
    if not isinstance(source_report, dict) or not isinstance(source_report.get('sources'), list):
        return source_report
    missing = {row['source_id'] for row in check.get('missing_sources', [])}
    if not missing:
        return source_report
    # 多保留一行让归一器仍能观察截断，不遍历不可信长列表或抹掉真实命中输出。
    rows = [{**row, 'status': 'offline', 'hit_count': 0, 'http_status': None, 'error_code': 'SOURCE_MISSING'}
            if isinstance(row, dict) and isinstance(row.get('source_id'), str) and row['source_id'] in missing
            else row for row in source_report['sources'][:max_sources + 1]]
    return {**source_report, 'sources': rows}


# LLM: query_health唯一来自纯规则，嵌入scripts_tool实际渲染的source_check，不解析模型回复。
# 函数用途: 合并健康回执、pin解析及可见指引。
def _query_result(owner_home, result, record, check, manifest, retries, resolution, *, notify, now):
    from .query_health import build_query_health

    output = _result_field(result, 'output_data', {})
    error = _result_field(result, 'error_code', '')
    report = output.get('source_report') if isinstance(output, dict) else None
    health = build_query_health(_preflight_source_report(report, check),
        manifest, retries, error, declared_sources=record.get('data_sources', []))
    if resolution.get('mode') == 'history' and error == 'SCRIPT_REVISION_DRIFT':
        resolution = {'mode': 'missing', 'reason': 'history_blob_missing'}
    previous = _result_field(result, 'source_check', {})
    merged = {**(previous if isinstance(previous, dict) else {}), **check,
              'query_health': health, 'pin_resolution': resolution}
    if notify and manifest is not None:
        _emit_query_alerts(owner_home, manifest['source_system'], health, now=now)
    if isinstance(result, dict):
        return {**result, 'source_check': merged}
    result.source_check = merged
    return result


# LLM: metadata只保存清单键，不授予访问权限；错误类型视作未声明。
# 函数用途: 读取当前脚本显式关联的Owner清单。
def _bound_source_manifest(owner_home, record):
    metadata = record.get('metadata', {})
    system = metadata.get('source_system') if isinstance(metadata, dict) else None
    return load_manifest(owner_home, system) if isinstance(system, str) and system else None


# LLM: 时限从接缝入口开始，非法时限仍交原runner返回其原配置错误，不新增解释路径。
# 函数用途: 取得包含预检和退避的整步截止时间。
def _query_deadline(record, options, started):
    try:
        timeout = float(options.get('timeout_seconds', record.get('timeout_seconds') or 30))
    except (ValueError, TypeError, OverflowError):
        return None
    return started + timeout if math.isfinite(timeout) and 0 < timeout <= 3600 else None


# LLM: 只重试结构化瞬态失败；清理未知或已交接外部投递不重放，最多两次且不重置步骤预算。
# 函数用途: 在原runner上执行有界的幂等重试并记录实际重试。
def _run_query_attempts(owner_home, script_id, inputs, runner, record, history, workspace_root, options,
                        *, deadline, max_retries=2, base_delay_seconds=0.1, max_delay_seconds=1.0):
    from .query_health import retry_is_safe, transient_failure_code

    retries, result = [], None
    while True:
        attempt_options = dict(options)
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                result = result or _preflight_failure(script_id, record, 'SCRIPT_TIMEOUT', {})
                break
            attempt_options['timeout_seconds'] = remaining
        with bind_script_execution_record(owner_home, script_id, workspace_root, record, history_record=history):
            result = runner.run_script(script_id, inputs, **attempt_options)
        output = _result_field(result, 'output_data', {})
        code = transient_failure_code(output.get('source_report') if isinstance(output, dict) else None,
                                      _result_field(result, 'error_code', ''))
        context = _result_field(result, 'escalation_context', {})
        uncertain = (isinstance(context, dict) and bool(context.get('cleanup_error'))
                     or bool(_result_field(result, 'delivery_receipts', ()))
                     or _result_field(result, 'effect_outcome') == 'unknown')
        if (not code or uncertain or options.get('offline_test') or not retry_is_safe(record) or len(retries) >= max_retries
                or deadline is None):
            break
        delay = jittered_backoff(len(retries) + 1, base_delay=base_delay_seconds, max_delay=max_delay_seconds)
        if delay >= deadline - time.monotonic():
            break
        time.sleep(delay)
        if time.monotonic() >= deadline:
            break
        retries.append({'attempt': len(retries) + 1, 'error_code': code, 'delay_ms': delay * 1000})
    return result, retries


# LLM: 历史代码保持当前授权上限；仅预期pin的版本/修订要求合法存储身份，旧记录默认revision=0不作拒绝依据。
# 函数用途: 兼容旧无版本脚本并保留正式pin拒绝门，继续解析合同、隔离源失败及有界重试，debug不写账。
def run_script_with_datasources(
    owner_home, script_id, inputs=None, *, runner=None, workspace_root=None, expected_script_pin=None,
    timeout_seconds=None, override_data_sources=None, network_access=None, options=None, now=None,
):
    from .script_runner import ScriptRunner, _EntrypointMissing, load_script

    started = time.monotonic()
    instant = time.time() if now is None else now
    bound = script_execution_record(owner_home, script_id, workspace_root)
    if (expected_script_pin is not None and bound is not None
            and (expected_script_pin.get('revision') or 'version' in expected_script_pin)
            and (type(bound.get('revision')) is not int or bound['revision'] < 1)):
        resolution = {'mode': 'missing', 'reason': 'history_blob_missing'}
        return _query_result(owner_home, _preflight_failure(script_id, {}, 'SCRIPT_REVISION_DRIFT', {}),
            {}, {}, None, [], resolution, notify=False, now=instant)
    run_opts = dict(options or {})
    for key, val in (('timeout_seconds', timeout_seconds), ('override_data_sources', override_data_sources),
                     ('network_access', network_access)):
        if val is not None:
            run_opts[key] = val
    with bind_script_workspace(owner_home, workspace_root):
        try:
            record = load_script(owner_home, script_id)[1]
        except _EntrypointMissing:
            code = 'SCRIPT_REVISION_DRIFT' if expected_script_pin and expected_script_pin.get('code_sha256') else 'ENTRYPOINT_MISSING'
            resolution = {'mode': 'missing', 'reason': 'history_blob_missing'}
            return _query_result(owner_home, _preflight_failure(script_id, {}, code, {}), {}, {},
                None, [], resolution, notify=False, now=instant)
        current = record
        record, history, resolution, historical_network = _resolve_execution_pin(owner_home, script_id, record, expected_script_pin)
        manifest = _bound_source_manifest(owner_home, current)
        if record is None:
            check = current.get('source_check', {})
            return _query_result(owner_home, _preflight_failure(script_id, current, 'SCRIPT_REVISION_DRIFT', check),
                current, check, manifest, [], resolution, notify=False, now=instant)
        if historical_network is False:
            run_opts['network_access'] = False
        check = _execution_source_check(owner_home, record, run_opts.get('override_data_sources'), workspace_root)
        status = check['status']
        notify = run_opts.get('record_summary', True)
        if status in ('source_missing', 'source_empty', 'source_added') and notify and manifest is None:
            emit_asset_im_notification(owner_home, event_type=status, title=str(record.get('name', script_id)),
                message=f'{script_id}: {status}', payload={'script_id': script_id, 'source_check': check})
        if status == 'source_empty' or status == 'source_missing' and not _partial_source_mode(record, check, manifest):
            code = 'DATASOURCE_MISSING' if status == 'source_missing' else 'DATASOURCE_EMPTY'
            return _query_result(owner_home, _preflight_failure(script_id, record, code, check), record, check,
                manifest, [], resolution, notify=notify, now=instant)
        result, retries = _run_query_attempts(owner_home, script_id, inputs,
            runner or ScriptRunner(owner_home, workspace_root=workspace_root), record, history, workspace_root, run_opts,
            deadline=_query_deadline(record, run_opts, started))
        return _query_result(owner_home, result, record, check, manifest, retries, resolution, notify=notify, now=instant)


# LLM: 签名与完整快照摘要使用相同严格规范JSON；不把dict插入顺序、空白或非有限浮点当授权依据。
# 函数用途: 生成固定UTF-8字节用于HMAC和冻结快照比较。
def _canonical(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


# LLM: 每层dict转只读代理、列表转tuple并复制，外部引用不能改变缓存中的访问等级或表范围。
# 函数用途: 将已验签的JSON绑定深度冻结成独立只读对象。
def _freeze_bindings(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze_bindings(item) for key, item in value.items()})
    if isinstance(value, (tuple, list)):
        return tuple(_freeze_bindings(item) for item in value)
    return value


# LLM: 缺失、坏JSON、非有限/过期时间和不正确schema均拒绝；所有错误只暴露同一稳定权限码。
# 函数用途: 通过原nofollow读口取得一个结构有效的run清单。
def _read_manifest(path):
    data = json.loads(read_text_beneath(path.parent, (path.name,)) or '{}')
    if (not isinstance(data, dict) or type(data.get('schema_version')) is not int or data['schema_version'] != 1
            or not isinstance(data.get('bindings'), dict) or type(data.get('expires_at')) not in (int, float)
            or not math.isfinite(data['expires_at']) or data['expires_at'] <= time.time()):
        raise ValueError('invalid runtime manifest')
    return data


# LLM: 只在可信bootstrap首次加载使用临时run密钥，立即从环境移除；只读缓存仅保存原path/全文摘要/冻结绑定，不保存重签密钥。
# 函数用途: 验证本run初始HMAC并建立一次性冻结快照，后续任何清单漂移或换路径拒绝。
def _manifest_bindings(raw):
    global _FROZEN_MANIFEST
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError('invalid runtime path')
    if _FROZEN_MANIFEST is not None and (raw != _FROZEN_MANIFEST[0] or MANIFEST_SECRET_ENV in os.environ):
        raise ValueError('runtime manifest changed')
    data = _read_manifest(path)
    digest = hashlib.sha256(_canonical(data)).digest()
    if _FROZEN_MANIFEST is None:
        key = bytes.fromhex(os.environ.pop(MANIFEST_SECRET_ENV, ''))
        if len(key) != 32:
            raise ValueError('invalid runtime key')
        expected = hmac.new(key, _canonical(data['bindings']), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, data.get('signature', '')):
            raise ValueError('invalid runtime signature')
        _FROZEN_MANIFEST = (raw, digest, _freeze_bindings(data['bindings']))
    elif not hmac.compare_digest(digest, _FROZEN_MANIFEST[1]):
        raise ValueError('runtime manifest changed')
    return _FROZEN_MANIFEST[2]


# LLM: 标准DataSourceSpec与任务access_contract是两个显式输入协议；冲突ID/访问等级或重复声明拒绝，不猜权限。
# 函数用途: 把声明归一为唯一ID到read/read_write的映射。
def declared_datasources(declared_specs):
    if not isinstance(declared_specs, (tuple, list)):
        raise ValueError('DATASOURCE_INVALID_CONTRACT')
    result = {}
    for item in declared_specs:
        if isinstance(item, DataSourceSpec):
            item = asdict(item)
        if not isinstance(item, dict):
            raise ValueError('DATASOURCE_INVALID_CONTRACT')
        source_id = item.get('source_id', item.get('id'))
        if 'source_id' in item and 'id' in item and item['source_id'] != item['id']:
            raise ValueError('DATASOURCE_CONTRACT_ID_CONFLICT')
        safe_asset_id(source_id)
        nested = item.get('query_scope', {}).get('access')
        access = item.get('access', nested or 'read')
        if access not in ('read', 'read_write') or nested is not None and nested != access or source_id in result:
            raise ValueError('DATASOURCE_INVALID_CONTRACT')
        result[source_id] = access
    return result


# LLM: 只有声明过的ID可解析秘密；尚未登记的旧查询源保留缺失标记，真正调用SDK时明确失败而非越权回退。
#   可写SQLite另签发规格指纹/revision/规格叶/物理闸门事实，随整份绑定签名冻结；SDK写者在共享闸门内据此复核。
# 函数用途: 冻结当前run所需的连接和认证快照。
def _resolve_bindings(store, declared_specs, workspace_root):
    result = {}
    for source_id, access in declared_datasources(declared_specs).items():
        try:
            spec = store.get_datasource_spec(source_id, workspace_root=workspace_root)
        except KeyError:
            result[source_id] = {'access': access, 'spec': None, 'secret': {}}
            continue
        result[source_id] = {'access': access, 'spec': asdict(spec), 'secret': store.resolve_secret(spec.credential_ref)}
        control = store.writer_control(spec, workspace_root=workspace_root) if access == 'read_write' else None
        if control is not None:
            result[source_id]['control'] = control
    return result


# LLM: 只返回签发过的精确规格叶与闸门叶，不含父目录；无控制事实的绑定没有可暴露的叶。
# 函数用途: 列出一个绑定的写者复核控制叶。
def _control_leaves(row):
    control = row.get('control')
    return (Path(control['spec_path']), Path(control['gate_path'])) if control else ()


# LLM: 宿主绑定也深度冻结；ContextVar隔离线程/异步任务并在退出恢复，Store与workspace仍仅受信调用者提供。
# 函数用途: 临时绑定只读连接快照供SDK受控调用及测试。
@contextmanager
def bind_runtime_datasources(store, declared_specs, *, workspace_root=None):
    token = _RUNTIME_BINDINGS.set(_freeze_bindings(_resolve_bindings(store, declared_specs, workspace_root)))
    try:
        yield
    finally:
        _RUNTIME_BINDINGS.reset(token)


# LLM: 宿主ContextVar优先；子进程首次验签后只返回冻结绑定，每次重读比较原清单，删除环境或文件不能重置权限。
# 函数用途: 取得当前只读数据源绑定，篡改/过期/坏签名统一PermissionError。
def current_datasource_bindings():
    bound = _RUNTIME_BINDINGS.get()
    if bound is not None:
        return bound
    raw = os.environ.get(MANIFEST_ENV)
    if not raw and _FROZEN_MANIFEST is None:
        return {}
    try:
        if not raw:
            raise ValueError('runtime manifest removed')
        return _manifest_bindings(raw)
    except (OSError, ValueError, TypeError, KeyError):
        raise PermissionError('DATASOURCE_INVALID_RUNTIME_MANIFEST') from None


# LLM: 根和文件由宿主冻结目录给定；仅解析声明连接，捕获秘密值先于其它可能失败的准备步骤。
# 类用途: 保存本次脚本的manifest生命周期、沙箱根与SDK启动包装。
def sdk_preload_bootstrap():
    """只读宿主指定的SDK包，不为Python包定位开放其父目录。"""
    return ('import runpy,sys,importlib.util as u;'
        'p=sys.argv.pop(1)+"/agent_py_agent";'
        's=u.spec_from_file_location("agent_py_agent",p+"/__init__.py",submodule_search_locations=[p]);'
        'm=u.module_from_spec(s);sys.modules["agent_py_agent"]=m;s.loader.exec_module(m);'
        'import agent_py_agent.runtime_sdk;')


class ScriptDatasourceRuntime:
    # LLM: SDK连接只支持可信预载Python；shell已登记连接在解密前拒绝，旧被动来源保留但不投递签名环境。
    # 函数用途: 为Python创建独立签名快照，普通shell及旧查询来源不接收重签能力。
    def __init__(self, owner_home, metadata, folder, environment, timeout, capture, *, workspace_root=None):
        self.owner_home = Path(owner_home)
        self.folder = Path(folder)
        self.parts = None
        self.readonly_control_paths = ()
        for key in (MANIFEST_ENV, MANIFEST_SECRET_ENV):
            environment.pop(key, None)
        contract = metadata.get('access_contract')
        sources = contract.get('data_sources', ()) if contract is not None else metadata.get('data_sources', ())
        if metadata.get('interpreter', 'python3') != 'python3':
            for source_id in declared_datasources(sources):
                try:
                    DatasourceStore(owner_home).get_datasource_spec(source_id, workspace_root=workspace_root)
                except KeyError:
                    continue
                raise PermissionError('DATASOURCE_PYTHON_RUNTIME_REQUIRED')
            self.read_roots, self.write_roots = self._roots({})
            return
        bindings = _resolve_bindings(DatasourceStore(owner_home), sources, workspace_root)
        values = secret_values([row['secret'] for row in bindings.values()])
        capture['datasource_variants'] = credential_echo_variants(values, include_whitespace=True)
        self.read_roots, self.write_roots = self._roots(bindings)
        # 规格/闸门控制叶只读暴露；ScriptRunner即使在更宽写根下也把它们列为受保护只读路径。
        self.readonly_control_paths = tuple(leaf for row in bindings.values() for leaf in _control_leaves(row))
        self.name = 'datasources-' + uuid.uuid4().hex + '.json'
        self.parts = (*self.folder.relative_to(self.owner_home).parts, self.name)
        run_secret = os.urandom(32).hex()
        signature = hmac.new(bytes.fromhex(run_secret), _canonical(bindings), hashlib.sha256).hexdigest()
        manifest = {'schema_version': 1, 'expires_at': time.time() + timeout + 5, 'bindings': bindings, 'signature': signature}
        write_text_atomic_beneath(self.owner_home, self.parts, json.dumps(manifest, ensure_ascii=False, allow_nan=False), file_mode=0o400)
        environment[MANIFEST_ENV] = str(self.folder / self.name)
        environment[MANIFEST_SECRET_ENV] = run_secret

    # LLM: SDK源码只读；数据库仅显式文件及其SQLite旁件，不能因为读一个库就开放整个Owner目录。
    # 函数用途: 给原沙箱增补本次声明连接必需的最小根。
    def _roots(self, bindings):
        reads, writes = [Path(__file__).resolve().parents[2]], []
        for row in bindings.values():
            spec = row['spec']
            if not spec or spec['kind'] != 'sqlite' or spec['database_path'] == ':memory:':
                continue
            path = Path(spec['database_path'])
            files = [path, *(Path(str(path) + suffix) for suffix in ('-wal', '-shm', '-journal'))]
            reads.extend(files)
            if row['access'] == 'read_write' and not spec['read_only']:
                writes.extend(files)
            reads.extend(_control_leaves(row))
        return tuple(reads), tuple(writes)

    # LLM: Python一律在用户代码/guard前预载当前SDK；绑定后不得改用shell解释器，原审计钩子保持。
    # 函数用途: 通过可信bootstrap冻结SDK数据源权限，再运行原脚本或原沙箱guard。
    def wrap_command(self, command, interpreter, *, guarded=False):
        if interpreter != 'python3':
            if self.parts is not None:
                raise PermissionError('DATASOURCE_PYTHON_RUNTIME_REQUIRED')
            return command
        # SDK包子树已在只读运行根内；显式加载包身份，避免FileFinder为定位包而列出未授权的仓库父目录。
        # 后续相对导入仍走原package.__path__，不把整个安装根增加为业务读取权限。
        bootstrap = sdk_preload_bootstrap() + 'runpy.run_path(sys.argv.pop(1),run_name="__main__")'
        return [*command[:3], '-c', bootstrap, str(Path(__file__).resolve().parents[3]), *command[3:]]

    # LLM: 只清理本对象创建的manifest，无绑定shell没有清单；nofollow失败明确报告，不悄悄保留秘密文件。
    # 函数用途: 在脚本所有退出路径删除临时绑定。
    def close(self):
        if self.parts is not None:
            unlink_file_beneath(self.owner_home, self.parts)
