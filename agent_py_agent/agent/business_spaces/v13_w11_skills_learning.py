"""Skill 管理与自学习工作台动作；只投影原生 Skill 文件与既有候选确认链。

写入只落在当前 owner 的 ``skills/<id>/SKILL.md``，沿 owner 配额、目录锁与 no-follow
原子写；候选列表、完整预览、确认和拒绝不新建第二份候选账本，分别复用原生
``/memory candidates`` 控制回执与 ``data/skill_proposals`` 提案记录。因此人工确认
始终绑定原 owner/actor/thread、用户实际看到的完整预览版本和目标版本 CAS。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from ..capability.skills import skill_catalog_roots
from ..common.cancellation import ToolCancelled, raise_if_cancelled
from ..common.directory_lock import locked_private_directory
from ..common.nofollow_fs import list_names_beneath, read_bytes_beneath, write_text_atomic_beneath
from ..conversation.business_access import BusinessError
from ..gateway_parts.business_api_v13 import (
    v13_require_access,
    v13_resolve_space,
    v13_start_model_job,
)
from .learning_candidate_flights import (
    CandidatePageReadFailure,
    page_failure_code,
    read_candidate_cards,
)
from .v13_store import v13_store_for

# 预览令牌只用于本进程内绑定本次用户看到的版本，不是持久账本；进程重启后旧令牌自然失效。
_PREVIEW_KEY = os.urandom(32)
_PREVIEW_RE = re.compile(r'spv1-([0-9]{10})-([0-9a-f]{24})([0-9a-f]{16})([0-9a-f]{16})')
_SKILL_ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')


# LLM: 时间只来自本次调用注入的时钟，持久与展示都使用统一 UTC。
# 函数用途: 生成契约要求的 UTC 时间戳。
def _now(call):
    return datetime.fromtimestamp(call.clock(), timezone.utc).isoformat()


# LLM: 每条记录读取前复核实时授权与 owner 归属，文件位置不等于访问权。
# 函数用途: 在当前动作边界上做实时权限末核。
def _require(call, record=None):
    v13_require_access(call, record)


# LLM: 规范 owner 路径只由可信调用上下文给出，不从参数拼接。
# 函数用途: 返回当前调用绑定的 owner home 路径对象。
def _home_paths(call):
    paths = getattr(getattr(call.context, 'host', None), 'home_paths', None)
    if paths is None or getattr(paths, 'owner_id', '') != call.owner_id:
        raise BusinessError('HOST_NOT_READY')
    return paths


# LLM: 内置 Skill 随仓库发布，只作为只读层参与列表，不在 owner 目录内写入。
# 函数用途: 返回内置技能根声明，缺失时为空。
def _builtin_roots():
    import agent_py_agent

    root = Path(agent_py_agent.__file__).resolve().parent / 'skills' / 'builtin'
    return ((root, 'builtin'),) if root.is_dir() else ()


# LLM: 自学 Skill 的归属只由原生登记表回答，不能凭目录位置推测。
# 函数用途: 读取当前 owner 的自学 Skill 名称集合。
def _learned_names(call):
    from ..capability.skill_learning_store import SkillLearningStore

    try:
        registry = SkillLearningStore.for_home(_home_paths(call)).load_registry()
    except (OSError, ValueError, RuntimeError) as error:
        raise BusinessError('HOST_NOT_READY') from error
    return set(registry.skills)


# LLM: 只有 owner 目录下的条目可能是自学 Skill，其它来源按原生来源名投影。
# 函数用途: 计算一条 Skill 的层。
def _layer(descriptor, learned):
    source = descriptor['metadata']['source']
    name = descriptor['metadata']['stable_id'].rsplit(':', 1)[-1]
    if source == 'owner':
        return 'learned' if name in learned else 'user'
    if source in ('workspace', 'builtin', 'learned'):
        return source
    return 'workspace'


# LLM: 版本引用必须来自本次实际正文，不能用展示名或更新时间代替。
# 函数用途: 返回一个 Skill 的正文摘要版本。
def _version_ref(descriptor):
    value = descriptor['metadata'].get('content_hash') or ''
    if not isinstance(value, str) or not value:
        raise BusinessError('HOST_NOT_READY')
    return value


# LLM: 目录判断不跟随链接，链接目录交给后续 no-follow 读叶明确失败。
# 函数用途: 判断技能目录内的一个相对分量是否为真实目录。
def _is_directory(root, parts):
    path = Path(root).joinpath(*parts)
    return path.is_dir() and not path.is_symlink()


# LLM: 只枚举目录名，不跟随目录链接；实际读取仍由 no-follow 读叶复核。
# 函数用途: 列出技能目录内的相对资源路径。
def _resource_paths(directory, *, limit=200):
    rows, pending = [], [()]
    while pending and len(rows) < limit:
        parts = pending.pop()
        for name in sorted(list_names_beneath(directory, parts)):
            if name.startswith('.'):
                continue
            child = (*parts, name)
            try:
                if _is_directory(directory, child):
                    if len(child) < 4:
                        pending.append(child)
                    continue
            except OSError:
                continue
            if child != ('SKILL.md',):
                rows.append('/'.join(child))
    return rows[:limit]


# LLM: 资源正文只给可解码的文本文件，超限时仍返回大小但不返回内容。
# 函数用途: 按契约投影技能目录内的文本资源。
def _resource_views(directory):
    views = []
    for path in _resource_paths(directory):
        try:
            raw = read_bytes_beneath(directory, tuple(path.split('/')), max_bytes=4 * 1024 * 1024)
        except (OSError, ValueError):
            continue
        if raw is None:
            continue
        text = None
        if len(raw) <= 64 * 1024:
            try:
                text = raw.decode('utf-8')
            except UnicodeDecodeError:
                text = None
        views.append({'path': path, 'size_bytes': len(raw), 'text': text})
    return views


# LLM: 列表条目同样来自原生发现顺序，只在投影时补目录与层。
# 函数用途: 把原生描述符投影成契约 SkillView。
def _view(descriptor, *, learned, index=None):
    metadata = descriptor.get('metadata') or {}
    directory = None
    if index:
        for key in (descriptor['name'], str(metadata.get('stable_id') or '').rsplit(':', 1)[-1],
                    descriptor['id'].rsplit(':', 1)[-1]):
            directory = index.get(key)
            if directory is not None:
                break
    return {'skill_id': descriptor['id'], 'name': descriptor['name'],
            'description': descriptor.get('summary') or '', 'layer': _layer(descriptor, learned),
            'enabled': bool(descriptor.get('enabled', True)), 'version_ref': _version_ref(descriptor),
            'tags': list(descriptor.get('tags') or []),
            'resources': _resource_paths(directory) if directory is not None else []}


# LLM: 目录索引只服务展示，不替代原生发现；一次列出只遍历一遍。
# 函数用途: 为当前 owner 建目录名到技能目录的映射。
def _directory_index(call):
    index, roots = {}, skill_catalog_roots(Path(call.owner_home).absolute(), None, _builtin_roots())
    for root, _source in roots:
        pending = [()]
        while pending:
            parts = pending.pop()
            names = list_names_beneath(root, parts)
            if 'SKILL.md' in names:
                index.setdefault(root.joinpath(*parts).name, root.joinpath(*parts))
                continue
            if len(parts) >= 4:
                continue
            for name in names:
                if name.startswith('.'):
                    continue
                try:
                    if _is_directory(root, (*parts, name)):
                        pending.append((*parts, name))
                except OSError:
                    continue
    return index


# LLM: 发现走原生适配器，列表与详情的来源顺序和去重规则保持一致。
# 函数用途: 返回当前 owner 可见的原生 Skill 描述符。
def _catalog(call):
    from ..assets.skill_adapter import list_owner_skill_descriptors

    return list_owner_skill_descriptors(call.owner_home, _builtin_roots())


# LLM: 详情按原生引用解析，缺失和坏文件都明确失败，不返回空成功。
# 函数用途: 读取一个 Skill 的原生描述符和正文。
def _descriptor(call, skill_id):
    from ..assets.skill_adapter import get_owner_skill_descriptor

    try:
        return get_owner_skill_descriptor(call.owner_home, skill_id, _builtin_roots(), include_body=True)
    except (FileNotFoundError, ValueError, OSError) as error:
        raise BusinessError('RESOURCE_NOT_FOUND') from error


# LLM: 不同层的同名 Skill 按工作区、用户、内置、自学依次遮蔽，列表与详情指向同一行。
# 函数用途: 按层优先级去重并排序原生描述符。
def _ordered(descriptors, learned):
    rank = {'workspace': 0, 'user': 1, 'builtin': 2, 'learned': 3}
    chosen = {}
    for descriptor in descriptors:
        layer = _layer(descriptor, learned)
        key = descriptor['name']
        if key not in chosen or rank[layer] < rank[chosen[key][0]]:
            chosen[key] = (layer, descriptor)
    return sorted(chosen.values(), key=lambda item: (rank[item[0]], item[1]['name'], item[1]['id']))


# LLM: 筛选条件、主体和动作共同绑定游标；改动任一条件都会让旧游标明确过期。
# 函数用途: 用进程内签名游标分页返回已投影的行。
def _page(rows, binding, *, cursor, limit):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise BusinessError('INVALID_SCHEMA')
    token_binding = hashlib.sha256(json.dumps([binding, rows], ensure_ascii=False, sort_keys=True,
                                              separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    position = 0
    if cursor is not None:
        try:
            token = json.loads(cursor)
            if (type(token) is not dict or set(token) != {'binding', 'position', 'signature'}
                    or token['binding'] != token_binding or type(token['position']) is not int
                    or not 0 <= token['position'] <= len(rows) or type(token['signature']) is not str):
                raise ValueError('cursor')
            expected = hmac.digest(_PREVIEW_KEY, json.dumps([token_binding, token['position']]).encode(),
                                   'sha256').hex()
            if not hmac.compare_digest(expected, token['signature']):
                raise ValueError('cursor')
            position = token['position']
        except (ValueError, TypeError, KeyError) as error:
            raise BusinessError('CURSOR_EXPIRED') from error
    end = min(position + limit, len(rows))
    next_cursor = None
    if end < len(rows):
        signature = hmac.digest(_PREVIEW_KEY, json.dumps([token_binding, end]).encode(), 'sha256').hex()
        next_cursor = json.dumps({'binding': token_binding, 'position': end, 'signature': signature},
                                 separators=(',', ':'))
    return {'items': rows[position:end], 'next_cursor': next_cursor,
            'coverage': 'partial' if next_cursor else 'complete'}


# LLM: 只读列表按层优先级与原生来源；分页游标绑定筛选条件，不能跨条件复用。
# 函数用途: 列出当前 owner 可见的 Skill。
def list_skills(call):
    _require(call)
    if call.params.get('space_id'):
        v13_resolve_space(call, call.params['space_id'])
    learned = _learned_names(call)
    index = _directory_index(call)
    rows = [_view(descriptor, learned=learned, index=index)
            for _layer_name, descriptor in _ordered(_catalog(call), learned)]
    layer = call.params.get('layer')
    enabled = call.params.get('enabled')
    query = call.params.get('query')
    if layer:
        rows = [row for row in rows if row['layer'] == layer]
    if enabled is not None:
        rows = [row for row in rows if row['enabled'] is enabled]
    if query:
        needle = query.casefold()
        rows = [row for row in rows if needle in row['name'].casefold() or needle in row['description'].casefold()]
    limit = call.params.get('limit')
    return _page(rows, [call.owner_id, call.action, layer, enabled, query],
                 cursor=call.params.get('cursor'), limit=50 if limit is None else limit)


# LLM: 正文与资源都从同一原生目录读取，缺失返回 404 而不是空成功。
# 函数用途: 读取一个 Skill 的正文和文本资源。
def get_skill(call):
    _require(call)
    if call.params.get('space_id'):
        v13_resolve_space(call, call.params['space_id'])
    learned = _learned_names(call)
    descriptor = _descriptor(call, call.params['skill_id'])
    index = _directory_index(call)
    view = _view(descriptor, learned=learned, index=index)
    directory = index.get(descriptor['name'])
    body = descriptor.get('body_markdown') or ''
    return {'skill': view, 'body_markdown': body[:200000],
            'resources': _resource_views(directory) if directory is not None else []}


# LLM: 目录名会成为真实路径分量，只接受单段安全字符，避免穿越与链接目标。
# 函数用途: 校验并返回可写入的技能目录名。
def _safe_skill_id(value):
    text = str(value or '')
    if _SKILL_ID_RE.fullmatch(text) is None or text in {'.', '..'}:
        raise BusinessError('INVALID_SCHEMA')
    return text


# LLM: 校验只在 owner 临时目录内解析，不写目录、不执行正文；失败逐项回报。
# 函数用途: 用原生解析器校验一份 SKILL.md 文本。
def _parse_body(call, body, skill_id=None):
    from ..capability.skills import parse_skill_file, split_skill_frontmatter

    if not isinstance(body, str):
        raise BusinessError('INVALID_SCHEMA')
    name = _safe_skill_id(skill_id) if skill_id else 'validation'
    root = Path(tempfile.mkdtemp(prefix='.v13-skill-', dir=str(call.owner_home)))
    try:
        path = root / 'skills' / name / 'SKILL.md'
        write_text_atomic_beneath(root, ('skills', name, 'SKILL.md'), body)
        try:
            card = parse_skill_file(path, require_frontmatter=True)
            meta, _body = split_skill_frontmatter(body)
        except (ValueError, OSError) as error:
            return {'valid': False,
                    'errors': [{'path': 'frontmatter', 'code': 'INVALID_FRONTMATTER',
                                'message': str(error)[:1000]}],
                    'warnings': [], 'descriptor': None}
    finally:
        shutil.rmtree(root, ignore_errors=True)
    warnings = []
    if not str(meta.get('name') or '').strip():
        warnings.append('未声明 name，使用技能ID作为名称')
    if not str(meta.get('when_to_use') or '').strip():
        warnings.append('未声明 when_to_use，模型可能难以判断适用场景')
    if skill_id and str(meta.get('name') or '').strip() not in {'', name}:
        warnings.append('frontmatter name 与技能ID不同，展示名以 frontmatter 为准')
    descriptor = {'name': card.name, 'description': card.description,
                  'when_to_use': card.when_to_use, 'category': card.category,
                  'scope': card.scope, 'tags': list(card.tags),
                  'risk_level': card.risk_level, 'enabled': bool(card.enabled)}
    return {'valid': True, 'errors': [], 'warnings': warnings[:50], 'descriptor': descriptor}


# LLM: 只报告结构化错误，不在响应里回显路径或正文。
# 函数用途: 校验一份待写入的 Skill 文本。
def validate(call):
    _require(call)
    return _parse_body(call, call.params['body_markdown'], call.params.get('skill_id'))


def _body_sha(text):
    return None if text is None else hashlib.sha256(text.encode()).hexdigest()


def _body_mutation_plan(call, skill_id, body):
    original = _existing_text(call, skill_id)
    descriptor = _descriptor(call, skill_id) if original is not None or call.action == 'skills.update' else None
    if call.action == 'skills.update' and _layer(descriptor, _learned_names(call)) != 'user':
        raise BusinessError('STATE_CONFLICT')
    return {
        'original_revision': _version_ref(descriptor) if descriptor is not None else None,
        'original_sha': _body_sha(original),
        'planned_sha': _body_sha(body),
        'staged_ref': ['skills', skill_id, 'SKILL.md'],
    }


def _mutation_conflict():
    return BusinessError('REVISION_CONFLICT', details={
        'attribution': 'unknown',
        'reason': 'skill_mutation_state_changed',
        'next_action': '重新读取技能和版本，核对这次操作回执再提交修改。',
    }, effect_outcome='unknown')


# 类用途: 原生写入前的 CAS 已在资产锁内确认前像变化，本次请求没有写入任何原生字节。
class _SkillCasRefused(BusinessError):
    pass


def _cas_refused():
    return _SkillCasRefused('REVISION_CONFLICT', details={
        'attribution': 'other_writer',
        'reason': 'skill_mutation_cas_refused',
        'next_action': '技能已被其它修改改变，本次没有写入；重新读取技能和当前版本，确认后用新的幂等键提交。',
    }, effect_outcome='not_started')


# 常量用途: 已结清技能操作的逐键终态事实前缀，键为该操作的回执键。
_SETTLED_OPERATION_PREFIX = 'skill-mutation-settled:'


# 函数用途: 生成一次被冲突结清的技能操作终态事实，保留原准备行作为来源记录。
def _settlement(prepared, error):
    return {'request_fingerprint': prepared['request_fingerprint'], 'operation': {**prepared, 'state': 'conflict'},
            'error': {'code': error.code, 'details': dict(error.details), 'effect_outcome': error.effect_outcome}}


# LLM: 先看未物化日志里的本笔事实，再点查逐键行；只读不恢复。
# 函数用途: 读取一个回执键对应的已结清技能操作，没有则返回 None。
def _settled_operation(store, state, receipt_key):
    fact_key = _SETTLED_OPERATION_PREFIX + receipt_key
    settled = (state.get('metadata_facts') or {}).get(fact_key)
    if settled is None:
        settled = store._rows('skill_operations').get('metadata', fact_key)
    if settled is not None and (type(settled.get('error')) is not dict
                                or type(settled.get('request_fingerprint')) is not str):
        raise BusinessError('STORE_UNAVAILABLE')
    return settled


# 函数用途: 在孤立准备行自己的前像口径下读取当前摘要与暂存位置。
def _orphan_state(call, skill_id, orphan):
    if orphan['action'] in ('skills.activate', 'skills.retire'):
        plan = _toggle_plan(call, orphan['action'] == 'skills.activate')
        return plan['original_sha'], plan['staged_ref']
    return _body_sha(_existing_text(call, skill_id)), ['skills', skill_id, 'SKILL.md']


# A third native image leaves the old effect unknown. Current-version authorization can
# release that reservation, while the original and planned images remain replayable.
def _reconcile_orphan(call, skill_id, store, digest, active_key, orphan, observe):
    pending = BusinessError('OUTCOME_UNKNOWN', details={
        'reason': 'skill_mutation_pending',
        'next_action': '使用上次的幂等键重试；若技能已变更，先调用 skills.get，再用允许的操作携带当前 expected_version_ref。',
    }, effect_outcome='unknown')
    expected = call.params.get('expected_version_ref')
    if expected is None:
        raise pending
    try:
        current = observe()
        if (call.action in ('skills.activate', 'skills.retire')
                and orphan['action'] in ('skills.activate', 'skills.retire')):
            orphan_sha, orphan_ref = current['original_sha'], current['staged_ref']
        else:
            orphan_sha, orphan_ref = _orphan_state(call, skill_id, orphan)
    except (BusinessError, OSError, ValueError) as exc:
        raise pending from exc
    if (current['original_revision'] != expected
            or (orphan_ref == orphan['staged_ref'] and orphan_sha in (orphan['original_sha'], orphan['planned_sha']))):
        raise pending

    def reconcile(metadata, _result):
        if metadata.get(active_key) != orphan:
            raise BusinessError('STORE_UNAVAILABLE')
        metadata.seal_fact(_SETTLED_OPERATION_PREFIX + orphan['receipt_key'], _settlement(orphan, _mutation_conflict()))
        metadata.pop(active_key)

    store.transaction('skill_operations', lambda _rows: {}, idempotency_key=uuid4().hex,
                      params_digest=digest, metadata_update=reconcile, record_receipt=False)


# LLM: 准入后在同一个原生资产锁内重读目标、比较CAS并做live末核；原子nofollow写不越owner。
# 函数用途: 原子写入一个用户层 Skill 正文。
def _write_skill_staged(call, skill_id, body, *, creating=False, plan=None):
    from ..assets import asset_root_lock
    from ..user_space.owner_quota import OwnerQuotaChange, owner_quota_enforcer_from_policy

    home = Path(call.owner_home)
    parts = ('skills', skill_id, 'SKILL.md')
    target = home.joinpath(*parts)
    skill_dir = home.joinpath('skills', skill_id)
    had_skill_dir = skill_dir.exists()
    wrote = False
    existing = None
    with owner_quota_enforcer_from_policy(home).admission() as admission:
        with asset_root_lock(home):
            existing = _existing_text(call, skill_id)
            if plan is not None and _body_sha(existing) != plan['original_sha']:
                raise _cas_refused()
            if creating:
                if existing is not None and existing != body:
                    raise BusinessError('STATE_CONFLICT')
            else:
                descriptor = _descriptor(call, skill_id)
                if _layer(descriptor, _learned_names(call)) != 'user':
                    raise BusinessError('STATE_CONFLICT')
                if _version_ref(descriptor) != call.params['expected_version_ref']:
                    raise BusinessError('REVISION_CONFLICT')
            admission.check([OwnerQuotaChange(target, len(body.encode('utf-8')))])
            _require(call)
            if existing != body:
                write_text_atomic_beneath(home, parts, body)
                wrote = True
            result = _skill_mutation_result(call, skill_id)

    def rollback():
        if not wrote:
            return True
        with owner_quota_enforcer_from_policy(home).admission() as rollback_admission:
            with asset_root_lock(home):
                if _existing_text(call, skill_id) != body:
                    return False
                if existing is None:
                    rollback_admission.check([OwnerQuotaChange(target, 0)])
                    if not target.is_symlink():
                        target.unlink(missing_ok=True)
                    if not had_skill_dir and skill_dir.is_dir() and not skill_dir.is_symlink():
                        try:
                            if not any(skill_dir.iterdir()):
                                skill_dir.rmdir()
                        except OSError:
                            pass
                else:
                    rollback_admission.check([OwnerQuotaChange(target, len(existing.encode('utf-8')))])
                    write_text_atomic_beneath(home, parts, existing)
        return True

    return result, rollback


def _write_skill(call, skill_id, body, *, creating=False):
    result, _ = _write_skill_staged(call, skill_id, body, creating=creating)
    return result


# 函数用途: 核查指定技能操作的耐久幂等回执是否已写入日志或历史行，状态未知返回 None 以防误删原生资产。
def _has_durable_skill_receipt(store, receipt_key, fingerprint):
    try:
        receipt = (store._read('skill_operations').get('receipts') or {}).get(receipt_key)
        if receipt is None:
            receipt = store._rows('skill_operations').get('receipts', receipt_key)
    except Exception:
        # 存储或日志不可读时不能确认提交未落盘，宁可保留原生技能资产也不误补偿。
        return None
    if receipt is None:
        return False
    if not isinstance(receipt, dict):
        return None
    return receipt.get('fingerprint') == fingerprint


# LLM: 这里只留原生资产变更的耐久结果回执，不复制技能权威状态；原Store绑定owner/subject/key。
# 函数用途: 按 owner 与已校验技能串行执行技能操作，覆盖回执预检、原生暂存、提交与补偿。
def _skill_receipted(call, *, staged, observe):
    _require(call)
    skill_id = _safe_skill_id(call.params.get('skill_id'))
    # 锁序保持为技能操作锁 → 配额 → 资产锁或登记锁。
    with locked_private_directory(Path(call.owner_home), relative_parts=('data', 'business_v13'),
                                  lock_name=f'.skill-operation-{skill_id}.lock'):
        return _skill_receipted_locked(call, skill_id, staged=staged, observe=observe)


def _skill_receipted_locked(call, skill_id, *, staged, observe):
    from .v13_history_rows import copy_value, encode

    _require(call)
    key = call.idempotency_key
    if type(key) is not str or not key or len(key) > 128:
        raise BusinessError('INVALID_SCHEMA')
    digest = hashlib.sha256(json.dumps([call.action, call.params, call.expected_revision],
        ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    store = v13_store_for(call)
    store._authorize()
    receipt_key = hashlib.sha256(encode([store.subject_id, store.action, key])).hexdigest()
    fingerprint = hashlib.sha256(encode(['skill_operations', store.action, digest, None])).hexdigest()
    state = store._read('skill_operations')
    receipt = (state.get('receipts') or {}).get(receipt_key)
    if receipt is None:
        receipt = store._rows('skill_operations').get('receipts', receipt_key)
    if receipt is not None:
        if receipt.get('fingerprint') != fingerprint:
            raise BusinessError('IDEMPOTENCY_CONFLICT')
        result = copy_value(receipt['result'])
        result.pop('_skill_operation', None)
        return result
    settled = _settled_operation(store, state, receipt_key)
    if settled is not None:
        # 已结清的冲突对原键是终态：同键重放只返回原结论，不再比较或写入原生资产。
        if settled['request_fingerprint'] != fingerprint:
            raise BusinessError('IDEMPOTENCY_CONFLICT')
        error = settled['error']
        raise BusinessError(error['code'], details=copy_value(error['details']), effect_outcome=error['effect_outcome'])

    active_key = 'skill-mutation:' + skill_id
    prepared = state.get('metadata', {}).get(active_key)
    if prepared is not None:
        if (not isinstance(prepared, dict) or prepared.get('state') != 'prepared'
                or prepared.get('skill_id') != skill_id
                or not {'receipt_key', 'request_fingerprint', 'original_sha', 'planned_sha', 'staged_ref'} <= prepared.keys()):
            raise BusinessError('STORE_UNAVAILABLE')
        if prepared.get('receipt_key') != receipt_key:
            _reconcile_orphan(call, skill_id, store, digest, active_key, prepared, observe)
            prepared = None
        elif prepared.get('request_fingerprint') != fingerprint or prepared.get('action') != call.action:
            raise BusinessError('IDEMPOTENCY_CONFLICT')
    # 只有本次调用自己写下的准备行才能把写前 CAS 拒绝当作整次操作未开始的证明。
    prepared_here = prepared is None

    try:
        observed = observe()
    except (BusinessError, OSError, ValueError) as exc:
        if prepared is not None:
            raise _mutation_conflict() from exc
        raise
    expected = call.params.get('expected_version_ref')
    if prepared is None:
        # 创建按正文 CAS：已有同正文是免写成功，异正文才是状态冲突，冲突不留占位。
        if call.action == 'skills.create' and observed['original_sha'] not in (None, observed['planned_sha']):
            raise BusinessError('STATE_CONFLICT')
        if expected is not None and observed['original_revision'] != expected:
            raise BusinessError('REVISION_CONFLICT')
        prepared = {**observed, 'state': 'prepared', 'idempotency_key': key,
                    'receipt_key': receipt_key, 'request_fingerprint': fingerprint,
                    'skill_id': skill_id, 'action': call.action}

        def prepare(metadata, result):
            if active_key in metadata:
                raise BusinessError('STORE_UNAVAILABLE')
            metadata[active_key] = prepared

        # 沿原事务日志持久化准备行。外层按技能互斥，配额和资产写锁尚未获取。
        store.transaction('skill_operations', lambda _rows: {},
                          idempotency_key=uuid4().hex, params_digest=digest, metadata_update=prepare, record_receipt=False)

    def finish(metadata, _result):
        if metadata.get(active_key) != prepared:
            raise BusinessError('STORE_UNAVAILABLE')
        metadata.pop(active_key)

    def abort(metadata, _result):
        if metadata.get(active_key) != prepared:
            raise BusinessError('STORE_UNAVAILABLE')
        metadata.pop(active_key)

    def settle(refusal):
        def update(metadata, _result):
            if metadata.get(active_key) != prepared:
                raise BusinessError('STORE_UNAVAILABLE')
            metadata.seal_fact(_SETTLED_OPERATION_PREFIX + receipt_key, _settlement(prepared, refusal))
            metadata.pop(active_key)
        return update

    if observed['staged_ref'] != prepared['staged_ref']:
        raise _mutation_conflict()
    rollback = None
    guarded_noop = (prepared_here and expected is not None and call.action in ('skills.activate', 'skills.retire')
                    and prepared['original_sha'] == prepared['planned_sha'])
    if observed['original_sha'] == prepared['planned_sha'] and not guarded_noop:
        result = _skill_mutation_result(call, skill_id)
    elif observed['original_sha'] == prepared['original_sha']:
        try:
            result, rollback = staged(prepared)
        except _SkillCasRefused as refusal:
            if not prepared_here:
                # 旧准备行的历史效果不能由哈希推断：保留占位，按未知冲突留给同键或带当前版本的新请求处理。
                raise _mutation_conflict() from refusal
            # 写前拒绝是确定的未开始：同一日志事务封存本键终态并释放占位，不改动其它修改留下的内容。
            try:
                store.transaction('skill_operations', lambda _rows: {}, idempotency_key=uuid4().hex,
                                  params_digest=digest, metadata_update=settle(refusal), record_receipt=False)
            except Exception as settlement_error:
                refusal.add_note('skill_mutation_settlement:' + type(settlement_error).__name__)
            raise
        except BusinessError as exc:
            if exc.effect_outcome == 'not_started':
                try:
                    after_failure = observe()
                    if (after_failure['staged_ref'] == prepared['staged_ref']
                            and after_failure['original_sha'] == prepared['original_sha']):
                        store.transaction('skill_operations', lambda _rows: {}, idempotency_key=uuid4().hex,
                                          params_digest=digest, metadata_update=abort, record_receipt=False)
                except (BusinessError, OSError, ValueError) as verification_error:
                    exc.add_note('skill_mutation_abort_check:' + type(verification_error).__name__)
            raise
    else:
        raise _mutation_conflict()

    def result_with_provenance(public_result):
        # 完成行随原公开回执物化，避免为每个阶段另留历史副本。
        return {**public_result, '_skill_operation': {**prepared, 'state': 'committed'}}

    try:
        return store.transaction('skill_operations', lambda _records: copy_value(result),
                                 idempotency_key=key, params_digest=digest, metadata_update=finish,
                                 receipt_view=result_with_provenance)
    except Exception as exc:
        # 正常错误只在确认回执未提交、原生补偿成功时释放准备行，崩溃留给同键恢复。
        if rollback is not None and _has_durable_skill_receipt(store, receipt_key, fingerprint) is False:
            try:
                if rollback():
                    store.transaction('skill_operations', lambda _rows: {}, idempotency_key=uuid4().hex,
                                      params_digest=digest, metadata_update=abort, record_receipt=False)
            except Exception as compensation_error:
                exc.add_note('skill_mutation_compensation:' + type(compensation_error).__name__)
        raise


def _skill_mutation_result(call, skill_id):
    return {'skill': _view(_descriptor(call, skill_id), learned=_learned_names(call), index=_directory_index(call))}


# LLM: 读取只沿 no-follow 链，缺失返回 None 供创建路径区分新增与同键重放。
# 函数用途: 读取用户层某个 Skill 的当前正文。
def _existing_text(call, skill_id):
    raw = read_bytes_beneath(Path(call.owner_home), ('skills', skill_id, 'SKILL.md'),
                             max_bytes=4 * 1024 * 1024)
    return None if raw is None else raw.decode('utf-8')


# LLM: 同键完整参数由耐久回执绑定；目标不存在检查和写入在原生同锁内完成。
# 函数用途: 创建一个用户层 Skill。
def create_skill(call):
    _require(call)
    skill_id = _safe_skill_id(call.params['skill_id'])
    body = call.params['body_markdown']
    parsed = _parse_body(call, body, skill_id)
    if not parsed['valid']:
        raise BusinessError('INVALID_SCHEMA')
    return _skill_receipted(
        call, observe=lambda: _body_mutation_plan(call, skill_id, body),
        staged=lambda plan: _write_skill_staged(call, skill_id, body, creating=True, plan=plan),
    )


# LLM: 只有用户层可改；同键先重放，CAS由原生资产锁内的当前正文决定，不在锁外比较。
# 函数用途: 按目标版本 CAS 更新用户层 Skill 正文。
def update_skill(call):
    _require(call)
    skill_id = _safe_skill_id(call.params['skill_id'])
    body = call.params['body_markdown']
    parsed = _parse_body(call, body, skill_id)
    if not parsed['valid']:
        raise BusinessError('INVALID_SCHEMA')
    return _skill_receipted(
        call, observe=lambda: _body_mutation_plan(call, skill_id, body),
        staged=lambda plan: _write_skill_staged(call, skill_id, body, plan=plan),
    )


def _toggle_plan(call, enabled):
    from ..assets.skill_adapter import SkillAdapter, _enabled_state_sha

    skill_id = _safe_skill_id(call.params['skill_id'])
    descriptor = _descriptor(call, skill_id)
    if _layer(descriptor, _learned_names(call)) not in {'user', 'learned'}:
        raise BusinessError('STATE_CONFLICT')
    adapter = SkillAdapter(call.owner_home)
    plan = adapter.plan_enabled(descriptor['id'], enabled)
    if 'expected_version_ref' in call.params:
        # Bind the public body digest to the same native image used by the write CAS.
        with adapter._enabled_state(descriptor['id'], writing=False) as (_, parts, body, meta):
            if _enabled_state_sha(parts, body, meta) != plan['original_sha']:
                raise BusinessError('REVISION_CONFLICT')
            plan['original_revision'] = _body_sha(body)
    return plan


def _toggle_staged(call, enabled, *, plan=None):
    from ..assets.skill_adapter import (
        SKILL_ENABLED_CAS_REFUSED,
        SkillAdapter,
        SkillSnapshotError,
        _enabled_state_sha,
    )

    _require(call)
    skill_id = _safe_skill_id(call.params['skill_id'])
    descriptor = _descriptor(call, skill_id)
    if _layer(descriptor, _learned_names(call)) not in {'user', 'learned'}:
        raise BusinessError('STATE_CONFLICT')
    prior_enabled = bool(descriptor.get('enabled', True))
    changed = prior_enabled != enabled if plan is None else plan['original_sha'] != plan['planned_sha']
    adapter = SkillAdapter(call.owner_home)
    try:
        if plan is not None and not changed:
            # A guarded no-op checks the native image under its lock without bumping the sidecar revision.
            with adapter._enabled_state(descriptor['id'], writing=True) as (_, parts, body, meta):
                if _enabled_state_sha(parts, body, meta) != plan['original_sha']:
                    raise _cas_refused()
                return _skill_mutation_result(call, skill_id), lambda: True
        if changed:
            _require(call)
            adapter.set_enabled(descriptor['id'], enabled, expected_sha=None if plan is None else plan['original_sha'])
    except SkillSnapshotError as error:
        if error.reason == SKILL_ENABLED_CAS_REFUSED:
            raise _cas_refused() from error
        raise _mutation_conflict() from error
    except BusinessError:
        raise
    except (ValueError, FileNotFoundError) as error:
        raise BusinessError('STATE_CONFLICT') from error
    result = _skill_mutation_result(call, skill_id)

    def rollback():
        if not changed:
            return True
        try:
            current = _descriptor(call, skill_id)
            if bool(current.get('enabled', True)) == enabled:
                SkillAdapter(call.owner_home).set_enabled(
                    current['id'], prior_enabled if plan is None else not enabled,
                    expected_sha=None if plan is None else plan['planned_sha'],
                )
                return True
        except (BusinessError, SkillSnapshotError, ValueError, FileNotFoundError):
            return False
        return False

    return result, rollback


# LLM: 启停只沿原生侧元数据锁与 owner 配额，已在目标态时不重复写。
# 函数用途: 切换一个可管理 Skill 的启停状态。
def _toggle(call, enabled):
    result, _ = _toggle_staged(call, enabled)
    return result


# LLM: 启用沿原生技能侧文件，重放返回旧回执而不覆写后来停用的当前状态。
# 函数用途: 启用一个用户层或自学 Skill。
def activate(call):
    return _skill_receipted(
        call, observe=lambda: _toggle_plan(call, True), staged=lambda plan: _toggle_staged(call, True, plan=plan),
    )


# LLM: 停用不删除正文与版本，真实变更与耐久结果回执使用同一幂等边界。
# 函数用途: 停用一个用户层或自学 Skill。
def retire(call):
    return _skill_receipted(
        call, observe=lambda: _toggle_plan(call, False), staged=lambda plan: _toggle_staged(call, False, plan=plan),
    )


# LLM: 回测只派发原生后台任务，HTTP 线程不执行模型；空间必须是真实记录。
# 函数用途: 为一个 Skill 创建在线回测作业。
def backtest(call):
    _require(call)
    descriptor = _descriptor(call, call.params['skill_id'])
    space_id = call.params.get('space_id')
    if not space_id:
        from ..gateway_parts.business_api_v13 import v13_call_frozen

        page = v13_call_frozen(call, 'spaces.list', {'limit': 1})
        space_id = page['items'][0]['space_id'] if page.get('items') else None
        if not space_id:
            raise BusinessError('INVALID_SCHEMA')
    body = descriptor.get('body_markdown') or ''
    cases = call.params.get('cases') or []
    instruction = ('对 Skill「' + descriptor['name'] + '」做在线回测。逐个执行给定用例，'
                   '最后只输出严格 JSON：{"skill_id": "' + descriptor['id'] + '", "cases_run": 整数, '
                   '"passed": 整数, "failed": 整数, "findings": ["每条不超过1000字"]}。\n'
                   '用例：' + json.dumps(cases, ensure_ascii=False, sort_keys=True) + '\n'
                   'Skill 正文：\n' + body[:20000])
    return v13_start_model_job(call, 'skill_backtest', instruction, space_id=space_id)


# LLM: 模型正文可能带代码围栏或解释文字，只取第一个完整 JSON 对象，不猜不补字段。
# 函数用途: 从模型输出中提取一个 JSON 对象。
def _json_object(text):
    if not isinstance(text, str):
        raise ValueError('模型输出不是文本')
    value = text.strip()
    if value.startswith('```'):
        lines = [line for line in value.splitlines() if not line.strip().startswith('```')]
        value = '\n'.join(lines).strip()
    try:
        parsed = json.loads(value)
    except ValueError:
        start, end = value.find('{'), value.rfind('}')
        if start < 0 or end <= start:
            raise
        parsed = json.loads(value[start:end + 1])
    if not isinstance(parsed, dict):
        raise ValueError('模型输出不是对象')
    return parsed


# LLM: 回测结果只接受结构化整数与有界文本，任何缺字段都让作业明确失败。
# 函数用途: 把模型输出收口成 skill_backtest 结果结构。
def finalize_backtest(text):
    value = _json_object(text)
    skill_id = value.get('skill_id')
    if not isinstance(skill_id, str) or not skill_id.strip() or len(skill_id) > 128:
        raise ValueError('skill_id 无效')
    counts = []
    for key in ('cases_run', 'passed', 'failed'):
        item = value.get(key)
        if type(item) is not int or item < 0:
            raise ValueError(key + ' 必须是非负整数')
        counts.append(item)
    findings = value.get('findings')
    if not isinstance(findings, list) or any(not isinstance(item, str) for item in findings):
        raise ValueError('findings 必须是字符串数组')
    return {'skill_id': skill_id.strip(), 'cases_run': counts[0], 'passed': counts[1],
            'failed': counts[2], 'findings': [item[:1000] for item in findings][:50]}


# LLM: 候选只投影原生账本；记忆候选来自 owner 候选库，Skill 候选来自原生提案目录。
# 函数用途: 返回当前 owner 的原生记忆候选服务。
def _memory_service(call):
    from ..memory_store.candidates import CandidateService

    return CandidateService(Path(_home_paths(call).owner_memory_candidates_jsonl))


# LLM: 缺失是正常空结果，损坏由原生服务明确抛出，不伪装成没有候选。
# 函数用途: 按编号读取一条记忆候选。
def _memory_get(call, candidate_id):
    try:
        return _memory_service(call).get(candidate_id)
    except KeyError:
        return None


# LLM: 原生候选状态不等于契约四态，映射只做展示投影，不改原状态机。
# 函数用途: 把原记忆候选状态映射成契约状态。
def _memory_status(value):
    mapping = {'observed': 'pending', 'pending_review': 'pending', 'approved': 'previewed',
               'promoted': 'confirmed', 'rejected': 'rejected'}
    if value in mapping:
        return mapping[value]
    return 'pending' if str(value).startswith('blocked_') else 'rejected'


# LLM: 标题与摘要只取候选正文的有界前缀，不回显内部证据或路径。
# 函数用途: 把原记忆候选投影成契约 LearningCandidate。
def _memory_row(candidate, now):
    content = str(getattr(candidate, 'content', '') or '')
    title = next((line.strip() for line in content.splitlines() if line.strip()), '记忆候选')[:300]
    created = getattr(candidate, 'created_at', '') or getattr(candidate, 'observed_at', '')
    created = str(created) if created else now
    return {'candidate_id': candidate.candidate_id, 'kind': 'memory', 'title': title,
            'summary': content[:4000], 'status': _memory_status(candidate.status),
            'source_thread_id': None, 'created_at': created}


# LLM: 提案服务是原生自学习 Skill 的唯一候选权威，不另存草稿或状态。
# 函数用途: 返回当前 owner 的原生 Skill 提案服务。
def _proposal_service(call):
    from ..capability.skill_proposals import SkillProposalService

    return SkillProposalService(_home_paths(call))


# LLM: 提案 ID 只接受原生 24 位十六进制，缺失返回 404。
# 函数用途: 按编号读取一条原生 Skill 提案。
def _proposal_get(call, proposal_id):
    from ..capability.skill_proposals import SkillProposalError

    try:
        return _proposal_service(call).show(proposal_id)
    except SkillProposalError as error:
        if error.code == 'SKILL_PROPOSAL_NOT_FOUND':
            raise BusinessError('RESOURCE_NOT_FOUND') from error
        if error.code == 'SKILL_PROPOSAL_INVALID_ID':
            raise BusinessError('INVALID_SCHEMA') from error
        raise BusinessError('HOST_NOT_READY') from error


# LLM: 目标版本取整条提案记录的摘要，任一字段变化都会让旧预览失效。
# 函数用途: 计算 Skill 提案的 CAS 版本引用。
def _proposal_version(proposal):
    raw = json.dumps(proposal.to_record(), ensure_ascii=False, sort_keys=True,
                     separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


# LLM: 提案状态是单向机，契约只投影待确认、已提交、已拒绝三态。
# 函数用途: 把原生提案状态映射成契约状态。
def _proposal_status(value):
    return {'pending_confirmation': 'pending', 'committed': 'confirmed',
            'rejected': 'rejected'}.get(value, 'pending')


# LLM: 摘要来自宿主按固定模板生成的草稿，不重新渲染或调用模型。
# 函数用途: 把原生 Skill 提案投影成契约 LearningCandidate。
def _proposal_row(proposal):
    title = ('经验 Skill 提案：' + proposal.target.skill_name)[:300]
    return {'candidate_id': proposal.proposal_id, 'kind': 'skill', 'title': title,
            'summary': str(proposal.draft.description or '')[:4000],
            'status': _proposal_status(proposal.status), 'source_thread_id': None,
            'created_at': proposal.created_at}


# LLM: 业务动作没有 IM 会话，确认窗口用稳定的空间线程键绑定本次用户与空间。
# 函数用途: 计算候选审核线程标识。
def _thread_id(call):
    space = call.params.get('space_id')
    return 'v13-space:' + str(space) if space else 'v13-owner:' + call.owner_id


# LLM: 身份只从可信home三要素重建；同键命令稳定重放，各子命令分别绑定，空间隔离会话。
# 函数用途: 构造原生候选控制使用的 Gateway 作用域。
def _control_scope(call, text):
    from ..gateway_parts.control_service import GatewayControlScope
    from ..user_space.owner_resolver import OwnerIdentity, resolve_owner_home

    paths = _home_paths(call)
    identity = OwnerIdentity(paths.owner_provider, paths.owner_kind, paths.owner_id.rsplit('/', 1)[-1])
    resolved = resolve_owner_home(paths.root, identity)
    if resolved.owner_id != call.owner_id or Path(resolved.home_dir).resolve() != Path(call.owner_home).resolve():
        raise BusinessError('HOST_NOT_READY')
    message = hashlib.sha256(json.dumps([call.owner_id, call.subject_id, call.action,
        call.idempotency_key, call.params, text], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return GatewayControlScope(str(call.subject_id), 'business', 'v13-learning:' + _thread_id(call),
        {'message_id': 'v13-' + message}, resolved_owner=identity)


# LLM: 原生预览回执是唯一 nonce 账，这里只走同一控制入口，不复制候选或确认状态。
# 函数用途: 执行一次原生 /memory candidates 控制命令并返回其结果。
def _memory_control(call, text):
    from contextlib import ExitStack

    from ..gateway_parts.control_operation_service import execute_gateway_control_operation
    from ..gateway_parts.memory_candidate_control import (
        memory_http_ingress,
        parse_memory_candidate_command,
    )
    from ..gateway_parts.paths import gateway_paths_from_root

    command = parse_memory_candidate_command(text)
    if not command.valid:
        raise BusinessError('INVALID_SCHEMA')
    paths = gateway_paths_from_root(Path(call.owner_home) / 'gateway')
    scope = _control_scope(call, text)
    background = getattr(call.services, 'background', None)
    if background is None:
        raise BusinessError('HOST_NOT_READY')
    try:
        with ExitStack() as stack:
            host = background._complete_host(call.context, stack) or call.context.host
            if getattr(host, 'memory_candidates', None) is None:
                raise BusinessError('HOST_NOT_READY')
            _require(call)
            with memory_http_ingress(scope, command, True) as issued:
                receipt = execute_gateway_control_operation(
                    host, paths, command, issued, command_text='/memory ' + command.value)
    except (OSError, RuntimeError, ValueError, TypeError) as error:
        raise BusinessError('HOST_NOT_READY') from error
    value = getattr(receipt, 'result', None)
    if not isinstance(value, dict):
        raise BusinessError('HOST_NOT_READY')
    return dict(value)


# LLM: 原控制结果码只做稳定映射，未识别的失败统一按宿主未就绪，不冒充成功。
# 函数用途: 把原生候选控制错误码映射为业务错误。
def _memory_error(code):
    mapping = {'MEMORY_CANDIDATE_NOT_REVIEWABLE': 'STATE_CONFLICT',
               'MEMORY_PREVIEW_NOT_FULLY_DISPLAYABLE': 'STATE_CONFLICT',
               'MEMORY_CONTROL_USE_AGENTS': 'STATE_CONFLICT',
               'MEMORY_CONTROL_NOT_USER_REQUEST': 'BUSINESS_ACCESS_DENIED',
               'MEMORY_CANDIDATE_VERSION_CHANGED': 'REVISION_CONFLICT',
               'MEMORY_PREVIEW_EXPIRED': 'STATE_CONFLICT',
               'MEMORY_PREVIEW_BINDING_MISMATCH': 'BUSINESS_ACCESS_DENIED',
               'MEMORY_CONTROL_RESULT_UNKNOWN': 'OUTCOME_UNKNOWN'}
    return BusinessError(mapping.get(str(code), 'HOST_NOT_READY'))


# LLM: 预览令牌不落盘，只把本次主体、线程与目标版本绑进签名；任何一项变化都自然失效。
# 函数用途: 生成 Skill 提案预览的绑定签名。
def _skill_signature(call, proposal_id, issued):
    material = '\x1f'.join([call.owner_id, str(call.subject_id), _thread_id(call), proposal_id, str(issued)])
    return hmac.new(_PREVIEW_KEY, material.encode('utf-8'), hashlib.sha256).hexdigest()


# LLM: 版本签名盖在绑定签名与目标版本上，确认时先核绑定再核 CAS。
# 函数用途: 生成 Skill 提案预览的目标版本签名。
def _version_signature(bind_signature, version_ref):
    return hmac.new(_PREVIEW_KEY, (bind_signature + '\x1f' + version_ref).encode('utf-8'),
                    hashlib.sha256).hexdigest()


# LLM: 令牌按十分钟窗口稳定，重放同一请求得到同一预览编号，窗口外必须重新预览。
# 函数用途: 构造 Skill 提案的预览编号。
def _skill_preview_id(call, proposal_id, version_ref):
    issued = int(call.clock()) // 600 * 600
    bind = _skill_signature(call, proposal_id, issued)
    return 'spv1-' + str(issued).zfill(10) + '-' + proposal_id + bind[:16] + _version_signature(bind, version_ref)[:16]


# LLM: 令牌格式、绑定、时效和目标版本分开核验，失败原因保持结构化。
# 函数用途: 解析并校验 Skill 提案预览编号。
def _skill_preview_target(call, preview_id, expected_version_ref):
    match = _PREVIEW_RE.fullmatch(preview_id) if 'spv1-' in preview_id else None
    if match is None:
        raise BusinessError('RESOURCE_NOT_FOUND')
    issued = int(match.group(1))
    now = int(call.clock())
    if not issued <= now < issued + 600:
        raise BusinessError('STATE_CONFLICT')
    bind = _skill_signature(call, match.group(2), issued)
    if not hmac.compare_digest(bind[:16], match.group(3)):
        raise BusinessError('BUSINESS_ACCESS_DENIED')
    if not hmac.compare_digest(_version_signature(bind, expected_version_ref)[:16], match.group(4)):
        raise BusinessError('REVISION_CONFLICT')
    return match.group(2)


def _candidate_cursor(binding, *, cursor=None, position=None, generations=None):
    if cursor is None and position is None:
        return None, None
    if cursor is not None:
        try:
            data, signature = json.loads(cursor)
            expected = hmac.digest(_PREVIEW_KEY, json.dumps([binding, data]).encode(), 'sha256').hex()
            key, versions = data
            if (type(key) is not list or len(key) != 3 or any(type(value) is not str for value in key)
                    or key[2] not in {'memory', 'skill'} or type(versions) is not str
                    or not hmac.compare_digest(expected, signature)):
                raise ValueError('cursor')
            return key, versions
        except (ValueError, TypeError) as error:
            raise BusinessError('CURSOR_EXPIRED', details={
                'reason': 'LEARNING_CANDIDATE_CURSOR_INVALID', 'next_action': '清除 cursor 后重新读取第一页。',
            }) from error
    data = [position, generations]
    signature = hmac.digest(_PREVIEW_KEY, json.dumps([binding, data]).encode(), 'sha256').hex()
    return json.dumps([data, signature], separators=(',', ':'))


def _candidate_order(row):
    return row['created_at'], row['candidate_id'], row['kind'] == 'memory'


def _candidate_read_failure(reason):
    retryable = reason in {'SKILL_PROPOSAL_INDEX_WARMING', 'SKILL_PROPOSAL_INDEX_BUSY',
                           'SKILL_PROPOSAL_INDEX_CHANGED', 'CANDIDATE_INDEX_WARMING', 'CANDIDATE_INDEX_CHANGED'}
    if retryable:
        step = '保留筛选条件稍后重试。若游标过期，清除 cursor 后从第一页重读。'
    else:
        step = '核对当前用户候选来源的可读性和宿主日志中的错误码，修复后从第一页重读。'
    return BusinessError('HOST_NOT_READY', details={'reason': reason, 'next_action': step},
                         effect_outcome='not_started')


# 候选索引按原生创建键读取，各取一行前瞻后归并。游标签名绑定调用范围、位置与来源版本。
def candidates_list(call):
    from ..capability.skill_proposal_index import (
        ProposalIndexUnavailable,
        has_warm_projection,
        proposal_source_stamp,
    )
    from ..capability.skill_proposals import SkillProposalError
    from ..contracts.memory_vocabulary import CANDIDATE_STATUSES
    from ..gateway_parts.io import gateway_request_remaining_seconds
    from ..memory_store.candidate_index_repair import publish
    from ..memory_store.candidate_page_index import CandidateIndexUnavailableError

    _require(call)
    kind, status = call.params.get('kind'), call.params.get('status')
    limit = call.params.get('limit', 50)
    if limit is None:
        limit = 50
    if type(limit) is not int or not 1 <= limit <= 100:
        raise BusinessError('INVALID_SCHEMA')
    binding = [call.owner_id, call.subject_id, call.action, kind, status, call.params.get('space_id')]
    position, previous = _candidate_cursor(binding, cursor=call.params.get('cursor'))
    boundary = tuple(position[:2]) if position is not None else None
    raise_if_cancelled()
    now = _now(call)
    rows, generations = [], [None, None]
    if kind in (None, 'memory'):
        statuses = None if status is None else frozenset(
            item for item in CANDIDATE_STATUSES if _memory_status(item) == status
        )
        try:
            service = _memory_service(call)
            query = (*binding, statuses, limit, boundary)

            def load_cards():
                try:
                    page = service.readonly_page(
                        statuses=statuses, limit=limit + 1, before=boundary,
                        project=lambda row: tuple(_memory_row(row, None).items()),
                    )
                except CandidateIndexUnavailableError as error:
                    if error.error_code == 'CANDIDATE_INDEX_WARMING':
                        raise_if_cancelled()
                        remaining = gateway_request_remaining_seconds()
                        deadline = None if remaining is None else time.monotonic() + remaining
                        try:
                            publish(_home_paths(call), deadline=deadline)
                        except sqlite3.Error as cause:
                            raise CandidatePageReadFailure(getattr(cause, 'sqlite_errorname', type(cause).__name__)) from cause
                    raise
                return page.generation, page.rows

            generations[0], cards = read_candidate_cards(service.path, query, load_cards)
            for card in cards:
                row = dict(card)
                row['created_at'] = row['created_at'] or now
                rows.append(row)
        except ToolCancelled:
            raise
        except (OSError, ValueError, RuntimeError) as error:
            raise _candidate_read_failure(getattr(error, 'error_code', type(error).__name__)) from error
    raise_if_cancelled()
    if kind in (None, 'skill') and status != 'previewed':
        native_status = {'pending': 'pending_confirmation', 'confirmed': 'committed', 'rejected': 'rejected'}.get(status)
        try:
            service = _proposal_service(call)
            inclusive = position is not None and position[2] == 'memory'
            query = (*binding, native_status, limit, boundary, inclusive)

            def load_proposal_cards(*, capture=None):
                proposals, generation = service.page(status=native_status, limit=limit + 1,
                                                     before=boundary, inclusive=inclusive, capture=capture)
                return generation, tuple(tuple(_proposal_row(proposal).items()) for proposal in proposals)

            if has_warm_projection(service.directory):
                generations[1], cards = read_candidate_cards(
                    service.directory, query, load_proposal_cards, stamp_for=proposal_source_stamp,
                    changed_error=lambda: ProposalIndexUnavailable('SKILL_PROPOSAL_INDEX_CHANGED'), capture_changes=True,
                )
            else:
                generations[1], cards = load_proposal_cards()
            rows.extend(dict(card) for card in cards)
        except (SkillProposalError, ProposalIndexUnavailable, CandidatePageReadFailure, OSError, sqlite3.Error) as error:
            raise _candidate_read_failure(page_failure_code(error)) from error
    raise_if_cancelled()
    # 游标只暴露来源代次的固定长度摘要，不携带文件身份元数据。
    version = hashlib.sha256(json.dumps(generations, separators=(',', ':')).encode()).hexdigest()
    if position is not None and previous != version:
        raise BusinessError('CURSOR_EXPIRED', details={
            'reason': 'LEARNING_CANDIDATE_SOURCE_CHANGED', 'next_action': '清除 cursor 后重新读取第一页。',
        })
    rows.sort(key=_candidate_order, reverse=True)
    continuation = None
    if len(rows) > limit:
        last = rows[limit - 1]
        continuation = _candidate_cursor(binding, position=[last['created_at'], last['candidate_id'], last['kind']],
                                         generations=version)
    return {'items': rows[:limit], 'next_cursor': continuation, 'coverage': 'partial' if continuation else 'complete'}


# LLM: 完整预览必须能返回用户将看到的全文和目标版本，不能只给摘要。
# 函数用途: 为一个候选生成完整预览并返回目标 CAS 版本。
def candidates_preview(call):
    _require(call)
    candidate_id = str(call.params['candidate_id'])
    now = _now(call)
    memory = _memory_get(call, candidate_id)
    if memory is not None:
        result = _memory_control(call, 'candidates preview ' + candidate_id)
        if not result.get('ok'):
            raise _memory_error(result.get('error_code'))
        details = result.get('details') or {}
        if details.get('state') != 'preview':
            raise BusinessError('STATE_CONFLICT')
        value = details.get('value') or {}
        return {'preview_id': details['nonce'], 'candidate': _memory_row(memory, now),
                'full_preview': json.dumps(value, ensure_ascii=False, sort_keys=True)[:200000],
                'target': {'kind': 'memory_candidate', 'candidate_id': candidate_id,
                           'promotion_target': value.get('promotion_target'),
                           'target_entry_id': value.get('target_entry_id')},
                'version_ref': details['version'],
                'expires_at': datetime.fromtimestamp(details['expires_at'], timezone.utc).isoformat()}
    proposal = _proposal_get(call, candidate_id)
    if proposal.status != 'pending_confirmation':
        raise BusinessError('STATE_CONFLICT')
    version = _proposal_version(proposal)
    issued = int(call.clock()) // 600 * 600
    return {'preview_id': _skill_preview_id(call, proposal.proposal_id, version),
            'candidate': _proposal_row(proposal),
            'full_preview': _render_proposal(proposal)[:200000],
            'target': {'kind': 'skill_proposal', 'skill_name': proposal.target.skill_name,
                       'before': proposal.target.before, 'revision': proposal.revision},
            'version_ref': version,
            'expires_at': datetime.fromtimestamp(issued + 600, timezone.utc).isoformat()}


# LLM: 预览正文使用原生固定模板渲染，和确认后真正安装的内容保持一致。
# 函数用途: 渲染一条 Skill 提案的完整 SKILL.md 文本。
def _render_proposal(proposal):
    from ..capability.skill_proposals import render_skill_markdown

    return render_skill_markdown(proposal.target.skill_name, proposal.draft)


# LLM: 确认必须核到原 owner/actor/thread、完整预览版本与目标 CAS 后才提交。
# 函数用途: 确认一条候选并返回候选终态和回执。
def candidates_confirm(call):
    _require(call)
    preview_id = str(call.params['preview_id'])
    expected = str(call.params['expected_version_ref'])
    now = _now(call)
    if preview_id.startswith('gwctl-msg-'):
        return _confirm_memory(call, preview_id, expected, now)
    proposal_id = _skill_preview_target(call, preview_id, expected)
    proposal = _proposal_get(call, proposal_id)
    if proposal.status == 'committed':
        return {'candidate': _proposal_row(proposal), 'receipt': dict(proposal.receipt)}
    if proposal.status != 'pending_confirmation':
        raise BusinessError('STATE_CONFLICT')
    if _proposal_version(proposal) != expected:
        raise BusinessError('REVISION_CONFLICT')
    outcome = _proposal_service(call).confirm(proposal.proposal_id, proposal.revision,
                                             actor=str(call.subject_id))
    if not outcome.ok:
        raise _proposal_error(outcome.code)
    return {'candidate': _proposal_row(outcome.proposal), 'receipt': dict(outcome.detail) | {'code': outcome.code}}


# LLM: 记忆候选确认先读原预览回执核对 CAS，再交给原生确认链，避免跨版本确认。
# 函数用途: 确认一条记忆候选。
def _confirm_memory(call, preview_id, expected, now):
    receipt = _memory_control(call, 'candidates receipt ' + preview_id)
    if not receipt.get('ok'):
        raise _memory_error(receipt.get('error_code'))
    details = receipt.get('details') or {}
    if details.get('version') != expected:
        raise BusinessError('REVISION_CONFLICT')
    if details.get('state') != 'preview':
        if details.get('state') != 'completed':
            raise BusinessError('STATE_CONFLICT')
        candidate = _memory_get(call, str(details.get('candidate_id') or ''))
        if candidate is None:
            raise BusinessError('RESOURCE_NOT_FOUND')
        return {'candidate': _memory_row(candidate, now),
                'receipt': {'state': details.get('state'), 'promotion': details.get('promotion') or {},
                            'candidate_version': details.get('version')}}
    result = _memory_control(call, 'candidates confirm ' + preview_id)
    final = result.get('details') or {}
    if not result.get('ok') and final.get('state') != 'completed':
        raise _memory_error(result.get('error_code'))
    candidate = _memory_get(call, str(final.get('candidate_id') or details.get('candidate_id') or ''))
    if candidate is None:
        raise BusinessError('RESOURCE_NOT_FOUND')
    return {'candidate': _memory_row(candidate, now),
            'receipt': {'state': final.get('state'), 'promotion': final.get('promotion') or {},
                        'candidate_version': details.get('version')}}


# LLM: 拒绝是终态；重复拒绝返回同一终态，不再改动候选或正文。
# 函数用途: 拒绝一条候选。
def candidates_reject(call):
    _require(call)
    preview_id = str(call.params['preview_id'])
    now = _now(call)
    if preview_id.startswith('gwctl-msg-'):
        result = _memory_control(call, 'candidates reject ' + preview_id)
        if not result.get('ok'):
            raise _memory_error(result.get('error_code'))
        details = result.get('details') or {}
        candidate = _memory_get(call, str(details.get('candidate_id') or ''))
        if candidate is None:
            raise BusinessError('RESOURCE_NOT_FOUND')
        return {'candidate': _memory_row(candidate, now)}
    match = _PREVIEW_RE.fullmatch(preview_id) if 'spv1-' in preview_id else None
    if match is None:
        raise BusinessError('RESOURCE_NOT_FOUND')
    issued = int(match.group(1))
    if not issued <= int(call.clock()) < issued + 600:
        raise BusinessError('STATE_CONFLICT')
    bind = _skill_signature(call, match.group(2), issued)
    if not hmac.compare_digest(bind[:16], match.group(3)):
        raise BusinessError('BUSINESS_ACCESS_DENIED')
    proposal = _proposal_get(call, match.group(2))
    if proposal.status == 'rejected':
        return {'candidate': _proposal_row(proposal)}
    if proposal.status != 'pending_confirmation':
        raise BusinessError('STATE_CONFLICT')
    outcome = _proposal_service(call).reject(proposal.proposal_id, proposal.revision)
    if not outcome.ok:
        raise _proposal_error(outcome.code)
    return {'candidate': _proposal_row(outcome.proposal or _proposal_get(call, proposal.proposal_id))}


# LLM: 原生提案结果码只做稳定映射，禁止把失败确认当成已安装。
# 函数用途: 把原生提案结果码映射为业务错误。
def _proposal_error(code):
    mapping = {'SKILL_PROPOSAL_NOT_FOUND': 'RESOURCE_NOT_FOUND',
               'SKILL_PROPOSAL_REVISION_MISMATCH': 'REVISION_CONFLICT',
               'SKILL_PROPOSAL_NOT_PENDING': 'STATE_CONFLICT',
               'SKILL_PROPOSAL_GUARD_BLOCKED': 'VERIFICATION_FAILED',
               'SKILL_PROPOSAL_TARGET_EXISTS': 'STATE_CONFLICT',
               'SKILL_PROPOSAL_STORAGE_LIMIT': 'LIMIT_EXCEEDED',
               'SKILL_PROPOSAL_SOURCE_MISSING': 'STATE_CONFLICT',
               'SKILL_PROPOSAL_SOURCE_CHANGED': 'STATE_CONFLICT',
               'SKILL_PROPOSAL_SOURCE_INACTIVE': 'STATE_CONFLICT'}
    return BusinessError(mapping.get(str(code), 'HOST_NOT_READY'))
