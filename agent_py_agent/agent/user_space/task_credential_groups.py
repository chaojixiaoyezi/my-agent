# LLM: 群共享只读取原私密凭据row；当前typed actor、完整实时成员和显式access_scope共同授权，摘要安全公开authentication与authentication_configured，不创建索引或缓存。
#   一个空间=一个凭据池：提交人只作账本元数据，不再作同群使用门；跨群/跨owner仍由owner目录与群身份严格隔离。
# 模块用途: 空间凭据池（群=group、飞书私聊与local/main=owner）：按origin/别名与“显式引用→最近验证→最近提交”解析当前凭据，
#   计算轮换/撤销后的有效状态、安全账本与“本空间无该系统凭据”诊断，并提供群共享发现摘要；损坏记录只计数跳过，不阻断整个空间池。
from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from ..capability.runtime_config_reload import capability_config_for_agent
from ..common.nofollow_fs import open_directory_beneath, read_text_beneath
from ..conversation.im_tool_approval import approval_recipient
from ..conversation.tool_approval_scope import tool_approval_scope, tool_approval_scope_is_current
from ..path_access_policy import PRIVATE_INTERACTIONS_OWNER_PARTS
from .group_authorization import group_chat_id
from .group_authorization_context import current_group_authority, group_operation_actor
from .owner_resolver import owner_identity_from_config
from .task_credential_schema import ALIAS_HINT, CredentialValidationError, credential_ready_expired
from .task_credential_storage import CredentialInputError, credential_stage

_RETIRED = frozenset({'revoked', 'cancelled', 'failed'})
_MANAGEMENT = frozenset({'configure', 'update', 'revoke', 'share'})


@dataclass(frozen=True)
class SubagentCredentialScope:
    """子执行只继承原任务的卡和本轮监控目标。兄弟执行填的卡不产生横向授权。"""

    root_task_id: str
    run_id: str
    job_id: str
    job_targets: frozenset[str]

    def allows(self, row: dict) -> bool:
        source = row.get('scope')
        if (isinstance(source, dict) and source.get('root_task_id') == self.root_task_id
                and source.get('run_id') in (self.root_task_id, self.run_id)):
            return True
        if _access_scope(row) == 'task':
            return bool(self.job_id and row.get('job_id') == self.job_id)
        return row['origin'] in self.job_targets or row.get('alias') in self.job_targets


def subagent_credential_scope(agent, scope) -> SubagentCredentialScope | None:
    if scope.agent_kind != 'subagent':
        return None
    from .task_credential_verification import current_consumer_run

    task_id, run = current_consumer_run(agent)
    if task_id != scope.root_task_id:
        raise CredentialInputError('CREDENTIAL_TASK_NOT_ACTIVE', '子执行与原任务不一致，未使用凭据。请回到原聊天继续。',
                                   stage='execution_scope')
    # 先跑脚本的固定卡片另有本轮认领、代次和脚本校验，不把它变成后续子执行的通用授权。
    targets = () if run.get('pre_script') else run.get('credential_targets', ())
    return SubagentCredentialScope(scope.root_task_id, scope.run_id, run.get('job_id', ''), frozenset(targets))


def require_task_reference(agent, scope, row):
    grant = subagent_credential_scope(agent, scope)
    if grant is not None and not grant.allows(row):
        raise target_not_granted('', binding_source='reference', target_kind='credential_ref')


def target_not_granted(target, *, binding_source, target_kind, targets=()):
    message, diagnostic = task_denial_notice(target, binding_source=binding_source, target_kind=target_kind,
                                             targets=targets)
    return CredentialInputError('CREDENTIAL_NOT_AUTHORIZED', message, stage='authorization',
                                effect_outcome='not_started', diagnostic=diagnostic)


def task_denial_notice(target, *, binding_source, target_kind, targets=()):
    """产生拒绝文案和结构化事实，供脚本在租约核验失败时保留原绑定。"""
    if binding_source == 'reference':
        reason = '这张凭据卡未授权给当前子任务'
        subject = '这张卡'
    else:
        label = {'script': '脚本绑定的目标', 'explicit': '指定的目标', 'command': '命令所需的目标'}[binding_source]
        reason = f'当前子任务未获授权使用{label} {target}'
        subject = target
    action = f'请原发起人在原聊天中决定是否授权本任务使用{subject}。确认后由主代理通过安全凭据卡或监控绑定完成授权。'
    message = f'{reason}，未使用凭据、未启动执行。{_binding_summary(targets)}{action}'
    diagnostic = {
        'reason': 'target_not_granted', 'target_kind': target_kind,
        'binding_source': binding_source, 'granted_to_task': False,
        'authorization_required_from': 'original_requester', 'authorization_channel': 'original_chat',
        'next_action': action,
    }
    if target:
        diagnostic['target'] = target
    if targets:
        diagnostic['targets'] = targets
    return message, diagnostic


def _binding_summary(targets):
    if not targets:
        return ''
    labels = []
    for item in targets:
        name = item['target']
        if 'origin' in item:
            name += f" [{item['origin']}]"
        state = '已授权' if item['granted_to_task'] else '未授权'
        labels.append(f'{name}（{state}）')
    return '脚本绑定了' + '、'.join(labels) + '。'


def invalid_task_binding(message, *, binding_source, targets=()):
    action = '请原发起人在原聊天中确认所需的凭据目标，由主代理核对绑定。'
    return CredentialInputError(
        'CREDENTIAL_BINDING_INVALID', f'{message}，未使用凭据、未启动执行。{_binding_summary(targets)}{action}', stage='authorization',
        diagnostic={'reason': 'binding_invalid', 'binding_source': binding_source, 'next_action': action,
                    **({'targets': targets} if targets else {}),
                    'authorization_required_from': 'original_requester', 'authorization_channel': 'original_chat'},
    )


# LLM: 默认选择只在部署能力明确开启的群生效；启用群缺实时身份则失败而非降级发卡。
#   飞书私聊与本机 local/main（含 TUI 发起）同为 owner 空间：带 URL 即 owner 池，不再看发起线程通道，保持 Feishu/TUI 对等。
# 函数用途: 在原申请入口决定新凭据采用群共享、owner空间池还是原任务作用域，不写记录或发送卡片。
def new_credential_access_scope(agent, scope, *, url: str = "") -> str:
    owner_kind = getattr(agent.home_paths, 'owner_kind', '')
    if owner_kind == 'group':
        capability = capability_config_for_agent(agent)
        if getattr(capability, 'im_group_shared_credentials_enabled', False) is not True:
            return 'task'
        _context(agent, scope)
        return 'group'
    has_url = isinstance(url, str) and bool(url.strip())
    if owner_kind in ('user', 'main'):
        return 'owner' if has_url else 'task'
    return 'task'


# LLM: group失败直接抛错；use只核调用者是本群当前成员且该row仍是池内当前可用记录（不核提交人）；
#   管理仍限原请求人/填写人，notification必须仍是未被替换的精确旧row而非resolver新ref。
# 函数用途: 给原使用和管理入口复用群授权；返回False只表示旧task记录仍须走原门。
def group_credential_access(agent, row, scope, operation='use') -> bool:
    if _access_scope(row) != 'group':
        return False
    actor, owner, chat = _context(agent, scope, require_enabled=operation not in {'status', 'revoke'})
    _validate_group_row(row, owner, chat)
    if operation in _MANAGEMENT:
        if actor.actor_id not in (row.get('actor_id'), row.get('submitter_actor_id')):
            _denied('只有原请求人或实际填写人可以管理这份群凭据。')
    elif operation == 'use':
        rows = _pool_rows(agent, owner, row['origin'])
        _require_current_row(row, rows)
        if row['credential_ref'] in _superseded(rows) or not _usable(row):
            _denied('该群凭据已被替换、撤销、拒绝或过期，未使用；请改用本群当前可用凭据。')
    elif operation == 'notification':
        rows = _pool_rows(agent, owner, row['origin'])
        _require_current_row(row, rows)
        if row['credential_ref'] in _superseded(rows):
            _denied('此凭据已被成功替换，不再发送旧认证拒绝通知。')
    elif operation != 'status':
        _denied('群凭据操作无效。')
    return True


# LLM: 旧group handle仅定位本群准确origin(+别名)，解析不写别名/复制密文；一次HTTP前选择实际row，失败不在同请求换账号重试。
#   显式引用仍可用即直接使用；已被替换/撤销/拒绝/过期时按空间池“最近验证→最近提交”改用当前凭据（轮换零改动）。
# 函数用途: 将监控或旧引用解析为本次实际可用凭据，调用方必须以返回row记录认证结果及requested/effective引用。
def resolve_group_credential(agent, row, scope, *, origin) -> dict:

    if _access_scope(row) != 'group':
        _denied('只有明确共享的群凭据可以解析当前可用引用。')
    _actor, owner, chat = _context(agent, scope)
    _validate_group_row(row, owner, chat)
    target = _origin(origin)
    if not target or row['origin'] != target:
        _denied('群凭据引用不属于此接口。')
    _require_current_row(row, _pool_rows(agent, owner, target))
    alias = str(row.get('alias') or '')
    selection = select_space_credential(agent, ('alias', alias) if alias else ('origin', target),
                                        explicit_ref=row['credential_ref'], authorize=False, scope=scope,
                                        require_origin=target)
    if selection.status != 'selected':
        raise space_credential_error(selection, stage='group_authorization')
    return selection.row


# LLM: 摘要只白名单标量，不复制headers/query/note/用户名/密文/任意metadata；name筛选不能把本人不可用误判成没有本人凭据。
# 函数用途: 让原凭据工具列出本群安全摘要或推荐同origin引用；不执行认证、不发送卡片。
def discover_group_credentials(agent, *, url='', name='', operation='list') -> dict:
    from .task_credential_forms import assert_credential_record_signature
    from .task_credentials import credential_usable_in_task

    if operation not in {'list', 'find'}:
        _denied('查找群凭据请将 operation 设为 list 或 find。')
    if not isinstance(name, str) or len(name) > 128:
        _denied('credential_name 须为不超过 128 个字符的名称。')
    current = getattr(agent, '_current_run_params', None)
    if current is None:
        _denied('当前凭据调用已失效。')
    scope = tool_approval_scope(agent, str(current.run_id or current.task_id))
    actor, owner, chat = _context(agent, scope, require_enabled=False)
    task_scope = subagent_credential_scope(agent, scope)
    origin = _origin(url) if url else ''
    if operation == 'find' and not origin:
        _denied('operation=find 需要完整的系统 url。')
    all_rows = _rows(agent, owner, chat, include_task=True)
    rows = [row for row in all_rows if _access_scope(row) == 'group']
    signed_own_tasks = []
    for row in all_rows:
        if _access_scope(row) != 'task' or row.get('submitter_actor_id') != actor.actor_id:
            continue
        try:
            assert_credential_record_signature(agent, row)
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            continue
        signed_own_tasks.append(row)
    active = _active_rows(rows, task_scope)
    active_combined_refs = {row['credential_ref'] for row in _active_rows([*rows, *signed_own_tasks])}
    active_own_tasks = [row for row in signed_own_tasks if row['credential_ref'] in active_combined_refs
                        and (task_scope is None or task_scope.allows(row))]
    enabled = getattr(capability_config_for_agent(agent), 'im_group_shared_credentials_enabled', False) is True
    if task_scope is not None:
        # 群发现原本只验任务卡。子执行还须验证用于判断归属的共享卡签名。
        match = ('origin', origin) if origin else None
        rows = active = pool_member_rows(agent.home_paths.owner_home_dir, owner, 'group', active, match=match) if enabled else []
    usable_own_tasks = [
        row for row in active_own_tasks
        if (origin or task_scope is not None) and (not origin or row['origin'] == origin)
        and _usable(row) and credential_usable_in_task(agent, row, scope)
    ]
    own_scope_tasks = [
        row for row in active_own_tasks
        if (not origin or row['origin'] == origin)
        and row.get('status') != 'pending'
        and row.get('status') not in _RETIRED
        and (
            credential_usable_in_task(agent, row, scope)
            or (
                isinstance(row.get('scope'), dict)
                and row['scope'].get('thread_id') == scope.thread_id
                and row.get('actor_id') == actor.actor_id
            )
        )
    ]
    if enabled:
        # 提交人只是元数据：own_present 仅如实告知，不改变候选集合或顺序。
        own_present = bool(_own_rows(active, actor.actor_id, origin or None)) or bool(own_scope_tasks)
        pool = ([row for row in active if row['origin'] == origin and _usable(row)] + usable_own_tasks) if origin else []
        candidates = [row for row in pool if not name or row.get('credential_name') == name]
        visible_group = [
            row for row in rows
            if (not origin or row['origin'] == origin) and (not name or row.get('credential_name') == name)
        ]
    else:
        own_present = bool(own_scope_tasks)
        candidates = (
            [row for row in usable_own_tasks if not name or row.get('credential_name') == name]
            if (operation == 'find' and origin)
            else []
        )
        visible_group = (
            [
                row for row in rows
                if (not origin or row['origin'] == origin) and (not name or row.get('credential_name') == name)
            ]
            if operation == 'list'
            else []
        )
    visible_own_tasks = [
        row for row in (usable_own_tasks if enabled or task_scope is not None else own_scope_tasks)
        if (operation == 'find' or task_scope is not None) and (not name or row.get('credential_name') == name)
    ]

    selected_row = sorted(candidates, key=selection_key)[0] if candidates else None
    selected = selected_row['credential_ref'] if selected_row is not None else ''
    reason = ('own_credential' if selected_row.get('submitter_actor_id') == actor.actor_id else 'group_credential') if selected else (
        'group_sharing_disabled' if (not enabled and not own_present) else 'list_only' if not origin else
        'no_usable_credential')
    active_refs = {row['credential_ref'] for row in active}
    group_entries = [
        _summary(
            row,
            actor.actor_id,
            task_scope=task_scope,
            superseded=row['credential_ref'] not in active_refs,
            usable_override=enabled and row['credential_ref'] in active_refs and _usable(row),
        )
        for row in _stable(visible_group)
    ]
    task_entries = [
        _summary(
            row,
            actor.actor_id,
            task_scope=task_scope,
            superseded=row['credential_ref'] not in active_combined_refs,
            usable_override=(
                row['credential_ref'] in active_combined_refs
                and _usable(row)
                and credential_usable_in_task(agent, row, scope)
            ),
        )
        for row in _stable(visible_own_tasks)
    ]
    result = {
        'credentials': group_entries + task_entries,
        'shareable_credentials': [] if task_scope is not None else [
            _summary(row, actor.actor_id)
            for row in _stable(all_rows)
            if enabled
            and _access_scope(row) == 'task'
            and (not origin or row['origin'] == origin)
            and (not name or row.get('credential_name') == name)
            and _shareable(agent, row, actor.actor_id)
        ],
        'selected_credential_ref': selected,
        'authentication': selected_row['authentication'] if selected_row is not None else '',
        'authentication_configured': (
            selected_row['authentication'] in ('basic', 'bearer', 'header', 'signature', 'login')
            if selected_row is not None
            else False
        ),
        'usable_in_current_task': selected_row is not None,
        'available_consumers': _available_consumers(selected_row, usable=True) if selected_row is not None else [],
        'selection_reason': reason,
        'selection_priority': (
            ('most_recently_verified' if selection_key(selected_row)[0] == 0 else 'most_recently_submitted')
            if selected_row is not None else ''
        ),
        'own_credential_present': own_present,
        'group_sharing_enabled': enabled,
        'unreadable': getattr(all_rows, 'unreadable', 0),
    }
    if operation == 'list' and task_scope is None:
        result['ledger'] = _space_ledger(agent, owner, 'group' if enabled else '')
    return result


# LLM: 个人站点凭据按owner/actor/origin发现，不跨人/跨群，支持list和find操作，不返回密码或密文。
# 函数用途: 列出或查找本人在当前站点已就绪的个人凭据，供跨任务自动复用。
def discover_owner_credentials(agent, *, url: str = '', name: str = '', operation: str = 'list') -> dict:
    if operation not in {'list', 'find'}:
        _denied('查找个人凭据请将 operation 设为 list 或 find。')
    if not isinstance(name, str) or len(name) > 128:
        _denied('credential_name 须为不超过 128 个字符的名称。')
    home = agent.home_paths
    if getattr(home, 'owner_kind', '') == 'group':
        _denied('当前来源不支持个人凭据查询。')
    current = getattr(agent, '_current_run_params', None)
    if current is None:
        _denied('当前凭据调用已失效。')
    scope = tool_approval_scope(agent, str(current.run_id or current.task_id))
    if not _scope_is_current(agent, scope):
        _denied('当前凭据调用已失效。')
    channel, actor_id = approval_recipient(agent, scope)
    task_scope = subagent_credential_scope(agent, scope)
    owner = asdict(owner_identity_from_config(agent.config))
    origin = _origin(url) if url else ''
    if operation == 'find' and not origin:
        _denied('operation=find 需要完整的系统 url。')
    owner_home = home.owner_home_dir
    with credential_stage('owner_discovery'):
        try:
            descriptor = open_directory_beneath(owner_home, PRIVATE_INTERACTIONS_OWNER_PARTS)
        except FileNotFoundError:
            descriptor = None
        if descriptor is not None:
            try:
                names = sorted(os.listdir(descriptor))
            finally:
                os.close(descriptor)
        else:
            names = []
        from .task_credential_forms import assert_credential_record_signature

        owner_rows = []
        task_rows = []
        for file_name in names:
            if re.fullmatch(r'cred_[0-9a-f]{32}\.json', file_name) is None:
                continue
            try:
                text = read_text_beneath(owner_home, (*PRIVATE_INTERACTIONS_OWNER_PARTS, file_name))
            except (OSError, UnicodeError):
                continue
            if not text:
                continue
            try:
                row = json.loads(text)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(row, dict):
                continue
            if row.get('kind') != 'task_credential':
                continue
            if row.get('access_scope', 'task') == 'task':
                if (row.get('owner') == owner and row.get('channel') == channel
                        and actor_id in (row.get('actor_id'), row.get('submitter_actor_id'))
                        and isinstance(row.get('origin'), str)
                        and row.get('credential_ref', '') + '.json' == file_name):
                    try:
                        if row['origin']:
                            _origin(row['origin'])
                        assert_credential_record_signature(agent, row)
                    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
                        continue
                    task_rows.append(row)
                continue
            if _access_scope(row) != 'owner':
                continue
            if row.get('schema_version') != 'task_credential.v2':
                continue
            if not isinstance(row.get('origin'), str) or not row['origin']:
                continue
            # owner 空间即一个池：提交/请求人只是元数据，只核原owner身份。
            if row.get('owner') != owner:
                continue
            if row.get('credential_ref') + '.json' != file_name:
                continue
            try:
                assert_credential_record_signature(agent, row)
            except (KeyError, OSError, RuntimeError, TypeError, ValueError):
                continue
            owner_rows.append(row)
    from .task_credentials import credential_public_view, credential_usable_in_task

    active = _active_rows(owner_rows, task_scope)
    active_combined = _active_rows([*owner_rows, *[r for r in task_rows if r.get('origin')]], task_scope)
    active_refs = {r['credential_ref'] for r in active}
    active_all_refs = {r['credential_ref'] for r in active_combined}
    own = _own_rows(active, actor_id, origin or None)
    own_task_scope = [
        r for r in task_rows
        if r['credential_ref'] in active_all_refs
        and (not origin or r.get('origin') == origin)
        and r.get('submitter_actor_id') == actor_id
        and r.get('status') != 'pending'
        and r.get('status') not in _RETIRED
        and (
            credential_usable_in_task(agent, r, scope)
            or (isinstance(r.get('scope'), dict) and r['scope'].get('thread_id') == scope.thread_id)
        )
    ]
    usable_owner = [
        r for r in active
        if (not origin or r.get('origin') == origin)
        and (not name or r.get('credential_name') == name)
        and _usable(r)
    ]
    usable_task = [
        r for r in task_rows
        if r['credential_ref'] in active_all_refs
        and r.get('origin')
        and (not origin or r.get('origin') == origin)
        and (not name or r.get('credential_name') == name)
        and _usable(r)
        and credential_usable_in_task(agent, r, scope)
    ]
    usable_candidates = [*usable_owner, *usable_task]
    visible = [
        r for r in (active if task_scope is not None else owner_rows)
        if (not origin or r.get('origin') == origin)
        and (not name or r.get('credential_name') == name)
    ]

    selected_row = sorted(usable_candidates, key=selection_key)[0] if (operation == 'find' and usable_candidates) else None
    selected = selected_row['credential_ref'] if selected_row is not None else ''
    own_present = bool(own or own_task_scope)
    reason = (
        'own_selected'
        if selected
        else (
            'list_only'
            if operation == 'list' or not origin
            else ('own_unavailable' if own_present else 'none')
        )
    )
    if task_scope is not None:
        task_visible = usable_task
    elif operation == 'list':
        task_visible = [
            r for r in task_rows
            if (not origin or r.get('origin') == origin)
            and (not name or r.get('credential_name') == name)
        ]
    else:
        task_visible = [
            r for r in task_rows
            if (not origin or r.get('origin') == origin)
            and (not name or r.get('credential_name') == name)
            and (
                r in usable_task
                or (
                    r['credential_ref'] in active_all_refs
                    and isinstance(r.get('scope'), dict)
                    and r['scope'].get('thread_id') == scope.thread_id
                )
            )
        ]
    task_entries = []
    for r in _stable(task_visible):
        superseded = r['credential_ref'] not in active_all_refs if r.get('origin') else False
        task_usable = not superseded and _usable(r) and credential_usable_in_task(agent, r, scope)
        task_entries.append({
            **_summary(r, actor_id, task_scope=task_scope, superseded=superseded, usable_override=task_usable),
            'submitted_at': r.get('submitted_at'),
            **{
                key: value
                for key, value in credential_public_view(r, r['credential_ref']).items()
                if key in ('expires_at', 'origin_task_id', 'secret_present')
            },
        })
    owner_entries = []
    for r in _stable(visible):
        superseded = r['credential_ref'] not in active_refs
        owner_usable = not superseded and _usable(r)
        owner_entries.append({
            **_summary(r, actor_id, task_scope=task_scope, superseded=superseded, usable_override=owner_usable),
            'submitted_at': r.get('submitted_at'),
            'expires_at': r.get('ready_expires_at', r.get('expires_at')),
        })
    result = {
        'status': 'ok',
        'operation': operation,
        'access_scope': 'owner',
        'origin': origin,
        'query_name': name,
        'total_count': len(visible) + len(task_visible),
        'task_scoped_count': len(task_visible),
        'usable_count': len(usable_candidates),
        'own_credential_present': own_present,
        'selected_credential_ref': selected,
        'authentication': selected_row['authentication'] if selected_row is not None else '',
        'authentication_configured': (
            selected_row['authentication'] in ('basic', 'bearer', 'header', 'signature', 'login')
            if selected_row is not None
            else False
        ),
        'usable_in_current_task': selected_row is not None,
        'available_consumers': _available_consumers(selected_row, usable=True) if selected_row is not None else [],
        'selection_reason': reason,
        'selection_priority': (
            ('most_recently_verified' if selection_key(selected_row)[0] == 0 else 'most_recently_submitted')
            if selected_row is not None else ''
        ),
        'credentials': owner_entries + task_entries,
    }
    if operation == 'list' and task_scope is None:
        result['ledger'] = _space_ledger(agent, owner, 'owner')
    return result


# LLM: 调用方已完成本空间身份核验（群实时成员门/owner执行门）；账本只含白名单元数据与有界消费轨迹，零明文。
# 函数用途: 生成 list 操作附带的完整安全空间账本。
def _space_ledger(agent, owner, pool_scope):

    return space_ledger(agent.home_paths.owner_home_dir, owner, pool_scope)


# LLM: 调用方须在凭据写锁外执行；不缓存成员，只核当前原claim/child attempt及原HostActor，status/revoke可不要求开关。
# 函数用途: 为一次发现/使用/管理读取准确群身份；未知、退群或分页不完整直接安全拒绝，不挂起等待。
def _context(agent, scope=None, *, require_enabled=True):
    try:
        home = agent.home_paths
        capability = capability_config_for_agent(agent)
        if (home.owner_kind != 'group' or require_enabled
                and getattr(capability, 'im_group_shared_credentials_enabled', False) is not True):
            _denied('当前来源未启用群共享凭据。')
        current = getattr(agent, '_current_run_params', None)
        if scope is None:
            scope = tool_approval_scope(agent, str(current.run_id or current.task_id))
        if not _scope_is_current(agent, scope):
            _denied('当前凭据调用已失效。')
        channel, actor_id = approval_recipient(agent, scope)
        link = agent.conversation_store.tasks.load(scope.root_task_id)
        if link is None:
            _denied('当前任务缺少原群来源。')
        actor = group_operation_actor(agent, link.thread_id)
        identity = owner_identity_from_config(agent.config)
        chat = group_chat_id(home)
        if (actor.channel, actor.actor_id) != (channel, actor_id) or (
                identity.provider, identity.owner_kind, identity.owner_id) != (home.owner_provider, 'group', chat):
            _denied('当前群凭据身份无法核验。')
        snapshot = current_group_authority(agent)
        if not _scope_is_current(agent, scope):
            _denied('群成员核验期间原执行已失效，未使用凭据。')
        if actor.actor_id not in snapshot.member_ids:
            _denied('当前发起人已不在本群，未使用群凭据。')
        return actor, asdict(identity), chat
    except CredentialInputError:
        raise
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        _denied('无法核验当前群身份与完整成员，请稍后重试；不要在聊天中发送密钥。')


# LLM: 慢成员REST前后都只复读原本地身份；子代还比对当前RunParams与canonical attempt，不用旧上下文借新代资格。
# 函数用途: 拒绝查询期间已取消、切换根任务或过期的执行，不再发成员请求。
def _scope_is_current(agent, scope):
    current = getattr(agent, '_current_run_params', None)
    return bool(current is not None and scope.active and scope.thread_id
        and str(current.task_id or '') == scope.root_task_id
        and (scope.agent_kind != 'subagent' or (str(current.run_id or '') == scope.run_id
            and scope.execution_attempt_id and str(current.attempt_id or '') == scope.execution_attempt_id))
        and tool_approval_scope_is_current(agent, scope))


# LLM: access_scope是宿主有限协议，不接受多语言别名；缺字段只保留旧task，未知值不能猜共享或降级。
# 函数用途: 解析原记录的共享范围，不从群路径或模型正文推断。
def _access_scope(row):
    if not isinstance(row, dict):
        _denied('凭据记录格式无效。')
    value = row.get('access_scope', 'task')
    if value not in ('task', 'group', 'owner'):
        _denied('凭据共享范围无法识别。')
    return value


# LLM: group row仍属于准确owner/channel/basegroup；共享仅解除actor/root/job隔离，不改变origin、网络权限或私密存储路径。
# 函数用途: 校验可共享的原记录出处，拒绝私聊、跨群和损坏结构。
def _validate_group_row(row, owner, chat):
    presentation = row.get('presentation')
    if (row.get('schema_version') != 'task_credential.v1' or row.get('kind') != 'task_credential'
            or row.get('owner') != owner or row.get('channel') != owner['provider']
            or not isinstance(presentation, dict) or presentation.get('kind') != 'group'
            or presentation.get('chat_id') != chat or not isinstance(row.get('actor_id'), str) or not row['actor_id']
            or not isinstance(row.get('status'), str)
            or row.get('submitter_actor_id') is not None and not isinstance(row['submitter_actor_id'], str)
            or not isinstance(row.get('origin'), str) or row['origin'] and _origin(row['origin']) != row['origin']):
        _denied('凭据不属于当前群或接口。')
    ref = row.get('credential_ref')
    if not isinstance(ref, str) or re.fullmatch(r'cred_[0-9a-f]{32}', ref) is None:
        _denied('凭据引用格式无效。')


# LLM: 只枚举原owner受保护目录的cred文件并沿原no-follow原语读取；损坏/未知scope不可被跳过后触发更高权限fallback。
# 函数用途: 在本次调用内读取原row集合，拒绝符号链接，不建索引、不解密、不改状态。
def _rows(agent, owner, chat, *, include_task=False):
    home = agent.home_paths.owner_home_dir
    with credential_stage('group_discovery'):
        try:
            descriptor = open_directory_beneath(home, PRIVATE_INTERACTIONS_OWNER_PARTS)
        except FileNotFoundError:
            return []
        try:
            names = sorted(os.listdir(descriptor))
        finally:
            os.close(descriptor)
        rows = _RowList()
        for name in names:
            if re.fullmatch(r'cred_[0-9a-f]{32}\.json', name) is None:
                continue
            try:
                text = read_text_beneath(home, (*PRIVATE_INTERACTIONS_OWNER_PARTS, name))
                row = json.loads(text) if text is not None else None
                if row is None or _access_scope(row) == 'owner':
                    if row is None:
                        rows.unreadable += 1
                    continue
                if _access_scope(row) == 'task' and (not include_task or not isinstance(row.get('presentation'), dict)
                        or row['presentation'].get('kind') != 'group'):
                    continue
                _validate_group_row(row, owner, chat)
                if row['credential_ref'] + '.json' != name:
                    _denied('凭据记录与引用冲突。')
            except (OSError, UnicodeError, ValueError):
                # 共享池里损坏/越界记录只是不可用，不能阻断其它成员的可用凭据；只计数，不记录内容。
                rows.unreadable += 1
                continue
            rows.append(row)
        return rows


class _RowList(list):
    """本次读取的原row集合，附带损坏/越界而被跳过的记录数。"""

    unreadable = 0


# LLM: 只读本群池内同origin已签名记录（复用空间池读取器），损坏记录跳过；不建索引或缓存。
# 函数用途: 取得判断替换/轮换与当前性所需的同origin群池记录。
def _pool_rows(agent, owner, origin):

    rows, _unreadable = read_space_credential_rows(agent.home_paths.owner_home_dir)
    return pool_member_rows(agent.home_paths.owner_home_dir, owner, 'group', rows, match=('origin', origin))


# LLM: 委托空间池的替换链/同提交人轮换判定，群与owner空间同一口径。
# 函数用途: 返回本次集合中已被替换的 {旧ref: 新ref}。
def _superseded(rows):

    return superseded_credentials(rows)


# LLM: 统一用空间池的替换/轮换判定排除已退役记录，环路失败关闭（成员全部退役）而不是抛出阻断整个池。
# 函数用途: 返回本次集合中仍为当前的记录。
def _active_rows(rows, task_scope=None):
    # 先算完整替换关系再收窄，隐藏的新卡不能让旧卡重新生效。
    retired = _superseded(rows)
    return [row for row in rows if row['credential_ref'] not in retired and (task_scope is None or task_scope.allows(row))]


# LLM: 请求row的身份/代次/状态/密文必须仍等于原记录；旧handle可已revoked但不能伪造scope/代次来跨群定位，也不复活旧密文。
#   只比较授权相关字段：验证时间、使用轨迹等账本元数据并发更新不应让同一记录失效。
# 函数用途: 在解析前拒绝已更换、损坏或并发改变的调用投影。
def _require_current_row(row, rows):
    keys = ('credential_ref', 'owner', 'channel', 'actor_id', 'submitter_actor_id', 'scope', 'origin', 'alias',
            'access_scope', 'generation', 'status', 'ready_expires_at', 'reference', 'ciphertext', 'authentication',
            'auth_config', 'header_name', 'presentation', 'replaces_ref', 'replaces_generation')
    if not any(all(item.get(key) == row.get(key) for key in keys) for item in rows):
        _denied('凭据记录已经变化，请重新读取原引用。')


# LLM: own只取实际填写人；主动撤销及未成功输入不计入。结果只作 own_credential_present 元数据，不再阻止使用他人凭据（R2）。
# 函数用途: 取得当前发起人的同origin原记录集合，名称和请求者不影响归属。
def _own_rows(rows, actor_id, origin):
    return [row for row in rows if (origin is None or row['origin'] == origin) and row.get('submitter_actor_id') == actor_id
        and row.get('status') != 'pending'
        and row.get('status') not in _RETIRED]


# LLM: 可用性只读原结构事实；已保存不等于已配置或验证，未知认证/坏deadline/拒绝记录不进入自动候选。
# 函数用途: 判断原共享row当前是否可交给既有HTTP认证器，不发网络验证。
def _usable(row):
    return (row.get('status') == 'ready' and row.get('verification_status') in ('unverified', 'verified')
        and row.get('authentication') in ('collected', 'basic', 'bearer', 'header', 'signature', 'login')
        and isinstance(row.get('submitter_actor_id'), str) and bool(row['submitter_actor_id'])
        and isinstance(row.get('ciphertext'), str) and bool(row['ciphertext'])
        and not credential_ready_expired(row, now=time.time()))


def _available_consumers(row, *, usable: bool) -> list[str]:
    """根据认证配置状态返回当前引用可安全交给的受控消费入口列表。"""
    if not usable:
        return []
    auth = row.get('authentication')
    if auth in ('basic', 'bearer', 'header', 'signature', 'login'):
        return ['web_fetch', 'run_command', 'browser_fill']
    if auth == 'collected':
        return ['run_command', 'browser_fill']
    return []


# LLM: 时间元数据允许有限int/float，拒绝bool/NaN/无限及整数溢出；坏值不能参与授权投影。
# 函数用途: 安全判断原记录时间是否可比较。
def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


# LLM: 时间只用于相同权限集合内的稳定推荐，不产生授权；缺失/畸形时间取0并以opaque ref破同分。
# 函数用途: 优先最近提交的有效凭据，重复发现不会随机换账号。
def _stable(rows):
    # LLM: 只排序本次已经核验的同权限集合，未知时间不得参与授权。
    # 函数用途: 生成有限数值时间与引用组成的稳定排序键。
    def key(row):
        value = row.get('submitted_at', 0)
        return (-(value if _finite(value) else 0), row['credential_ref'])
    return sorted(rows, key=key)


# LLM: origin只通过原结构URL规范器，无query/用户名输出；不扩大原HTTP网络门。
# 函数用途: 将调用目标归一到准确scheme/host/port，拒绝伪造站点。
def _origin(url):
    from .task_credentials import credential_origin

    if not isinstance(url, str):
        _denied('url 须为完整的 http 或 https 地址。')
    try:
        return credential_origin(url) if url else ''
    except CredentialValidationError as exc:
        _denied(str(exc))


# LLM: 只投影明确公开的标量；名称属于用户非秘密标签，其余任意metadata不透传；认证方式仅放行已知枚举，未知记录标unknown。
# 函数用途: 为群成员展示引用、origin、可用状态、认证方式与本人/管理资格，不暴露账号或密文。
def _summary(row, actor_id, *, task_scope=None, superseded=False, usable_override=None):
    name = row.get('credential_name', '')
    usable = (
        bool(usable_override)
        if usable_override is not None
        else (_access_scope(row) == 'group' and not superseded and _usable(row))
    )
    return {'credential_ref': row['credential_ref'], 'access_scope': _access_scope(row), 'origin': row['origin'],
        **({'alias': row['alias']} if task_scope is not None and row.get('alias') else {}),
        'name': name[:128] if isinstance(name, str) else '',
        'status': row.get('status') if row.get('status') in ('pending', 'ready', 'expired', 'revoked', 'cancelled', 'failed') else 'unknown',
        'verification_status': row.get('verification_status') if row.get('verification_status') in ('unverified', 'verified', 'rejected') else 'unknown',
        'authentication': row.get('authentication') if row.get('authentication') in ('collected', 'basic', 'bearer', 'header', 'signature', 'login') else 'unknown',
        'authentication_configured': row.get('authentication') in ('basic', 'bearer', 'header', 'signature', 'login'),
        'usable': usable, 'usable_in_current_task': usable,
        'available_consumers': _available_consumers(row, usable=usable),
        'own': row.get('submitter_actor_id') == actor_id,
        'superseded': superseded, 'can_manage': actor_id in (row.get('actor_id'), row.get('submitter_actor_id'))}


# LLM: 旧task仅向其原请求人/填写人展示可share摘要，原卡MAC由同一宿主校验器负责；不自动公开或改写。
# 函数用途: 判断本人可无须重填升级的旧群卡，坏签名只是不列出可分享引用。
def _shareable(agent, row, actor_id):
    from .task_credential_forms import assert_credential_record_signature

    if row.get('status') != 'ready' or actor_id not in (row.get('actor_id'), row.get('submitter_actor_id')):
        return False
    try:
        assert_credential_record_signature(agent, row)
        return True
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return False


# LLM: 错误只携固定宿主说明与码，不携路径、平台响应、秘密或模型正文，不转换成pending等待。
# 函数用途: 统一拒绝群凭据越界或缺事实，保留原凭据工具的安全错误协议。
def _denied(message):
    raise CredentialInputError('CREDENTIAL_NOT_AUTHORIZED', message, stage='group_authorization', effect_outcome='not_started')


# ---- 空间凭据池（R1/R2/R4/R7/R8）：群与 owner 空间共用的读取、选择、账本与执行解析 ----

_LOGGER = logging.getLogger(__name__)
_FILE_RE = re.compile(r'cred_[0-9a-f]{32}\.json\Z')
_ALIAS_RE = re.compile(r'[a-z0-9][a-z0-9._-]{0,63}\Z')
_HTTP_AUTH = frozenset({'basic', 'bearer', 'header', 'signature', 'login'})
_KNOWN_AUTH = _HTTP_AUTH | {'collected'}
_SUBMITTED_STATES = frozenset({'ready', 'expired', 'revoked'})
MISSING_SPACE_CREDENTIAL_TEXT = '本空间无该系统凭据'

# 凭据到期前提前多少秒发出一次去重的到期提醒；单张卡可用 expiry_warning_seconds 覆盖。
SPACE_CREDENTIAL_EXPIRY_WARNING_SECONDS = 3 * 86400


# LLM: 别名只是本空间可读系统标识，不是权限；只接受小写ASCII短标识，非法输入明确拒绝不猜测。
# 函数用途: 规范化可选系统别名，空值返回空串。
def normalize_credential_alias(value) -> str:
    if value is None or value == '':
        return ''
    if not isinstance(value, str):
        raise CredentialValidationError('alias 须为文本，请提供系统别名。')
    alias = value.strip().lower()
    if not _ALIAS_RE.fullmatch(alias):
        raise CredentialValidationError(ALIAS_HINT)
    return alias


# LLM: 目标只认 http(s) URL（取规范origin）或系统别名两种形态；不接受引用、账号或任意文本。
# 函数用途: 将任务提供的 credential_target 解析为 ('origin', origin) 或 ('alias', alias)。
def parse_credential_target(value) -> tuple[str, str]:
    from .task_credentials import credential_origin

    if not isinstance(value, str) or not value.strip():
        raise CredentialInputError('TOOL_INVALID_ARGUMENTS', 'credential_target 必须是目标系统 URL 或系统别名。',
                                   stage='validation', diagnostic={'field': 'credential_target'})
    text = value.strip()
    if text.lower().startswith(('http://', 'https://')):
        try:
            return 'origin', credential_origin(text)
        except ValueError:
            raise CredentialInputError('TOOL_INVALID_ARGUMENTS', 'credential_target URL 无效：需要完整的 http/https 地址且不含账号或片段。',
                                       stage='validation', diagnostic={'field': 'credential_target'}) from None
    try:
        return 'alias', normalize_credential_alias(text)
    except ValueError as exc:
        raise CredentialInputError('TOOL_INVALID_ARGUMENTS', f'credential_target 无效：{exc}。',
                                   stage='validation', diagnostic={'field': 'credential_target'}) from None


# LLM: 群仅在部署开启群共享时成池；个人私聊与 local/main 均按 owner 成池；其它来源不成池。
# 函数用途: 返回当前空间的凭据池范围，空串表示本空间没有共享池。
def space_pool_scope(agent) -> str:
    kind = getattr(getattr(agent, 'home_paths', None), 'owner_kind', '')
    if kind == 'group':
        enabled = getattr(capability_config_for_agent(agent), 'im_group_shared_credentials_enabled', False) is True
        return 'group' if enabled else ''
    return 'owner' if kind in ('user', 'main') else ''


# LLM: 只枚举本owner受保护目录的cred文件并沿no-follow原语读取；坏文件计数跳过，不跟随符号链接、不记录内容。
# 函数用途: 读取空间内全部凭据记录（含非池范围），返回(rows, unreadable)。
def read_space_credential_rows(owner_home) -> tuple[list[dict], int]:
    home = Path(owner_home)
    try:
        descriptor = open_directory_beneath(home, PRIVATE_INTERACTIONS_OWNER_PARTS)
    except FileNotFoundError:
        return [], 0
    try:
        names = sorted(os.listdir(descriptor))
    finally:
        os.close(descriptor)
    rows, unreadable = [], 0
    for name in names:
        if _FILE_RE.fullmatch(name) is None:
            continue
        try:
            text = read_text_beneath(home, (*PRIVATE_INTERACTIONS_OWNER_PARTS, name))
            row = json.loads(text) if text else None
        except (OSError, UnicodeError, ValueError):
            unreadable += 1
            continue
        if not isinstance(row, dict) or row.get('kind') != 'task_credential' or row.get('credential_ref') != name[:-5]:
            unreadable += 1
            continue
        rows.append(row)
    return rows, unreadable


# LLM: 只认原提交事实（提交时间+ready期限或显式不限期），坏时间不能让旧记录被视为已提交。
# 函数用途: 判断一条记录是否曾成功提交过秘密。
def credential_was_submitted(row) -> bool:
    submitted, deadline = row.get('submitted_at'), row.get('ready_expires_at')
    return (row.get('status') in _SUBMITTED_STATES and _finite(submitted) and submitted > 0
            and _finite(deadline) and deadline >= 0
            and (deadline > 0 or (type(row.get('ttl_seconds')) is int and row['ttl_seconds'] == 0)))


# LLM: 群行须属本群且schema原样，个人行须v2；签名用宿主现有交互密钥核验，不创建密钥。坏签名只是不入池。
# 函数用途: 从空间全部记录中筛出属于当前池的、身份可核验的记录。
def pool_member_rows(owner_home, owner: dict, pool_scope: str, rows, *, match=None, task_scope=None) -> list[dict]:
    from .task_credential_forms import verify_credential_row_signature_for_home

    members = []
    for row in rows:
        if row.get('access_scope', 'task') != pool_scope or row.get('owner') != owner:
            continue
        if match is not None and not _matches(row, *match):
            continue
        if not isinstance(row.get('origin'), str) or not row['origin']:
            continue
        if task_scope is not None and not task_scope.allows(row):
            continue
        if pool_scope == 'owner' and row.get('schema_version') != 'task_credential.v2':
            continue
        if pool_scope == 'group':
            presentation = row.get('presentation')
            if (row.get('schema_version') != 'task_credential.v1' or not isinstance(presentation, dict)
                    or presentation.get('kind') != 'group' or presentation.get('chat_id') != owner.get('owner_id')):
                continue
        try:
            verify_credential_row_signature_for_home(owner_home, row)
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            continue
        members.append(row)
    return members


# LLM: 替换链沿原replaces_ref/代次/提交事实；同一提交人对同一origin+别名的新提交视为轮换，旧记录退役；环路成员全部退役（失败关闭）。
# 函数用途: 计算池内已被替换/轮换的记录，返回 {旧ref: 新ref}。
def superseded_credentials(rows) -> dict[str, str]:
    indexed = {row['credential_ref']: row for row in rows if isinstance(row.get('credential_ref'), str)}
    replaced: dict[str, str] = {}
    for row in rows:
        old_ref = row.get('replaces_ref')
        old = indexed.get(old_ref) if isinstance(old_ref, str) else None
        if (old is None or old_ref == row['credential_ref'] or not credential_was_submitted(row)
                or row.get('origin') != old.get('origin')
                or type(row.get('replaces_generation')) is not int or type(old.get('generation')) is not int
                or row['replaces_generation'] != old['generation'] or old['generation'] < 1
                or row.get('actor_id') not in (old.get('actor_id'), old.get('submitter_actor_id'))):
            continue
        # 环路中的每个成员都作为某条边的旧端出现，因此全部退役（失败关闭），不会让任一旧秘密复活。
        replaced[old_ref] = row['credential_ref']
    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        submitter = row.get('submitter_actor_id')
        if not credential_was_submitted(row) or not isinstance(submitter, str) or not submitter:
            continue
        groups.setdefault((row.get('origin'), str(row.get('alias') or ''), submitter), []).append(row)
    for members in groups.values():
        if len(members) < 2:
            continue
        ordered = sorted(members, key=lambda item: (item['submitted_at'], int(item.get('generation') or 0), item['credential_ref']))
        newest = ordered[-1]['credential_ref']
        for item in ordered[:-1]:
            replaced.setdefault(item['credential_ref'], newest)
    return replaced


# LLM: 有效状态只投影原结构事实；被替换/轮换按revoked呈现并另给replaced_by，不推断密码正确性。
# 函数用途: 计算账本与选择共用的 effective_status。
def effective_credential_status(row, *, now=None, replaced_by='') -> str:
    now = time.time() if now is None else now
    status = row.get('status')
    if status in ('pending', 'cancelled', 'failed'):
        return status
    if status == 'revoked' or replaced_by:
        return 'revoked'
    if status == 'expired':
        return 'expired'
    if status != 'ready':
        return 'unknown'
    if row.get('verification_status') == 'rejected':
        return 'rejected'
    if credential_ready_expired(row, now=now):
        return 'expired'
    return 'valid' if row.get('verification_status') == 'verified' else 'unverified'


# LLM: 可用只看原结构事实；HTTP 消费方另要求已声明宿主认证方案，collected 仅供脚本/浏览器原字段读取。
# 函数用途: 判断一条池内记录当前能否交给指定消费方。
def credential_row_usable(row, *, now=None, consumer='any') -> bool:
    now = time.time() if now is None else now
    usable = (row.get('status') == 'ready' and row.get('verification_status') in (None, 'unverified', 'verified')
              and row.get('authentication') in _KNOWN_AUTH
              and isinstance(row.get('ciphertext'), str) and bool(row['ciphertext'])
              and credential_was_submitted(row) and not credential_ready_expired(row, now=now))
    return usable and (consumer != 'http' or row.get('authentication') in _HTTP_AUTH)


# LLM: 选择键固定：已验证者按最近验证时间优先，其余按最近提交时间，最后以opaque ref打破同分，重复选择结果稳定。
# 函数用途: 生成R4多账号选择排序键。
def selection_key(row) -> tuple:
    verified_at = row.get('verified_at')
    submitted = row.get('submitted_at') if _finite(row.get('submitted_at')) else 0
    if row.get('verification_status') == 'verified' and _finite(verified_at):
        return (0, -verified_at, -submitted, row['credential_ref'])
    return (1, 0, -submitted, row['credential_ref'])


# LLM: 只按记录声明的认证方案推出将注入的头名，供 web_fetch 自动匹配避开调用方显式同名头；不读秘密。
# 函数用途: 返回一条凭据在HTTP注入时会占用的请求头名（小写）。
def credential_injected_header_names(row) -> frozenset[str]:
    auth = row.get('authentication')
    config = row.get('auth_config') if isinstance(row.get('auth_config'), dict) else {}
    if auth in ('basic', 'bearer'):
        names = {'authorization'}
    elif auth == 'header':
        names = {str(row.get('header_name') or 'Authorization').lower()}
    elif auth == 'signature':
        names = {str(config.get('header') or 'X-Signature').lower()}
    elif auth == 'login':
        names = {str(config.get('token_header') or 'Authorization').lower(), 'cookie',
                 str(config.get('csrf_header') or 'X-CSRF-Token').lower()}
    else:
        names = set()
    return frozenset(names)


def _matches(row, kind: str, value: str) -> bool:
    return row.get('origin') == value if kind == 'origin' else str(row.get('alias') or '') == value


@dataclass(frozen=True)
class SpaceCredentialSelection:
    """一次空间池解析的结论；row 为宿主记录投影（含密文字段，仅供宿主内部继续授权与解密），绝不直接返回模型。"""

    status: str
    target_kind: str
    target: str
    pool_scope: str
    row: dict | None = None
    reason: str = ''
    origin: str = ''
    alias: str = ''
    known_count: int = 0
    usable_count: int = 0
    unavailable_reason: str = ''  # 仅宿主诊断，不把未入池的记录投影给调用者。

    @property
    def credential_ref(self) -> str:
        return str(self.row['credential_ref']) if self.row else ''

    def public(self) -> dict:
        return {'schema': 'space-credential-selection.v1', 'status': self.status, 'target_kind': self.target_kind,
                'target': self.target, 'pool_scope': self.pool_scope, 'credential_ref': self.credential_ref,
                'selection_reason': self.reason, 'origin': self.origin, 'alias': self.alias,
                'known_count': self.known_count, 'usable_count': self.usable_count}


def _current_scope(agent):
    from ..conversation.tool_approval_scope import ToolApprovalScopeUnavailable, tool_approval_scope

    current = getattr(agent, '_current_run_params', None)
    if current is None:
        raise CredentialInputError('CREDENTIAL_TASK_NOT_ACTIVE', '当前调用缺少活动任务上下文，未解析空间凭据。',
                                   stage='execution_scope')
    try:
        return tool_approval_scope(agent, str(current.run_id or current.task_id))
    except ToolApprovalScopeUnavailable:
        raise CredentialInputError('CREDENTIAL_TASK_NOT_ACTIVE', '当前任务执行范围不可用，未解析空间凭据。',
                                   stage='execution_scope') from None


# LLM: 群调用者须是本群当前成员（复用原实时成员门）；个人/local/main 须当前活动执行；只核调用身份，不核提交人。
# 函数用途: 在使用空间池前确认调用者属于本空间且执行仍有效。
def authorize_space_caller(agent, pool_scope, scope=None):

    scope = scope if scope is not None else _current_scope(agent)
    if pool_scope == 'group':
        _context(agent, scope)
        return scope
    if getattr(agent.home_paths, 'owner_kind', '') not in ('user', 'main') or not _scope_is_current(agent, scope):
        raise CredentialInputError('CREDENTIAL_NOT_AUTHORIZED', '当前任务执行已失效或不属于本空间，未使用空间凭据。',
                                   stage='authorization')
    return scope


def _replacement_alias(members, replaced, reference, now):
    # 只用替换链给出修正提示，绝不把后继当作旧别名的授权。环路或失效的后继不作推荐。
    seen = set()
    while reference in replaced:
        if reference in seen:
            return ''
        seen.add(reference)
        reference = replaced[reference]
    successor = next((row for row in members if row['credential_ref'] == reference), None)
    return str(successor.get('alias') or '') if successor and credential_row_usable(successor, now=now) else ''


# LLM: 只读当前owner目录；authorize=False 仅用于随后必经原授权门（web_fetch认证器）的预选，避免重复成员REST。
# 函数用途: 按R4顺序为目标(origin或别名)选择本空间当前可用凭据，并触发去重的到期提醒。
def select_space_credential(agent, target, *, consumer='any', explicit_ref='', authorize=True, scope=None,
                            notify_expiry=True, require_origin='', now=None,
                            task_scope: SubagentCredentialScope | None = None) -> SpaceCredentialSelection:
    kind, value = target if isinstance(target, tuple) else parse_credential_target(target)
    pool_scope = space_pool_scope(agent)
    if not pool_scope:
        return SpaceCredentialSelection('disabled', kind, value, '')
    home = agent.home_paths.owner_home_dir
    owner = asdict(owner_identity_from_config(agent.config))
    from .task_credential_storage import credential_stage

    with credential_stage('space_pool_read'):
        rows, _unreadable = read_space_credential_rows(home)
        # 别名只能缩小待验签的站点范围。改名后旧行仍存为 ready，必须让同源新卡参与退役判定。
        if kind == 'alias' and not require_origin:
            origins = {row['origin'] for row in rows if row.get('alias') == value and isinstance(row.get('origin'), str)}
            candidates = (row for row in rows if isinstance(row.get('origin'), str) and row['origin'] in origins)
            members = pool_member_rows(home, owner, pool_scope, candidates)
        else:
            members = pool_member_rows(home, owner, pool_scope, rows, match=('origin', require_origin or value))
    # 只收窄可选记录，下面仍用完整的同源成员判断旧卡是否退役。
    submitted = [row for row in members if _matches(row, kind, value) and credential_was_submitted(row)
                 and (task_scope is None or task_scope.allows(row))]
    if not submitted:
        if task_scope is not None and value not in task_scope.job_targets:
            return SpaceCredentialSelection('not_granted', kind, value, pool_scope)
        foreign = any(row.get('owner') != owner and _matches(row, kind, value) for row in rows)
        return SpaceCredentialSelection('missing', kind, value, pool_scope, origin=value if kind == 'origin' else '',
                                        unavailable_reason='foreign' if foreign else 'missing',
                                        alias=value if kind == 'alias' else '')
    if authorize:
        authorize_space_caller(agent, pool_scope, scope)
    replaced = superseded_credentials(members)
    now = time.time() if now is None else now
    current = [row for row in submitted if row['credential_ref'] not in replaced]
    if kind == 'alias' and not current:
        sample = next((row for row in submitted if row['credential_ref'] == explicit_ref), None)
        sample = sample or min(submitted, key=selection_key)
        alias = _replacement_alias(members, replaced, sample['credential_ref'], now) if task_scope is None else ''
        return SpaceCredentialSelection('replaced', kind, value, pool_scope, origin=sample['origin'], alias=alias)
    usable = [row for row in current if credential_row_usable(row, now=now, consumer=consumer)]
    if notify_expiry:
        _notify_expiring(agent, current, now)
    explicit = next((row for row in usable if row['credential_ref'] == explicit_ref), None) if explicit_ref else None
    if explicit is not None:
        chosen, reason = explicit, 'explicit'
    elif usable:
        chosen = sorted(usable, key=selection_key)[0]
        reason = 'most_recently_verified' if selection_key(chosen)[0] == 0 else 'most_recently_submitted'
    else:
        status = 'unusable'
        if consumer == 'http' and any(credential_row_usable(row, now=now) for row in current):
            status = 'unconfigured'
        sample = sorted(current or submitted, key=selection_key)[0]
        states = {effective_credential_status(row, now=now) for row in current}
        return SpaceCredentialSelection(status, kind, value, pool_scope, origin=str(sample.get('origin') or ''),
                                        unavailable_reason=states.pop() if len(states) == 1 else 'unusable',
                                        alias=str(sample.get('alias') or ''), known_count=len(current))
    _LOGGER.info('space_credential_selection target_kind=%s pool_scope=%s credential_ref=%s reason=%s candidates=%s',
                 kind, pool_scope, chosen['credential_ref'], reason, len(usable))
    return SpaceCredentialSelection('selected', kind, value, pool_scope, row=chosen, reason=reason,
                                    origin=str(chosen.get('origin') or ''), alias=str(chosen.get('alias') or ''),
                                    known_count=len(current), usable_count=len(usable))


# LLM: 到期提醒按 ref+代次+期限去重，阈值读卡上声明或已登记默认常数；通知失败不影响选择。
# 函数用途: 对临近ready期限的当前凭据发出一次到期提醒。
def _notify_expiring(agent, rows, now):
    from .task_credential_verification import notify_credential_event

    for row in rows:
        deadline = row.get('ready_expires_at')
        if row.get('status') != 'ready' or not _finite(deadline) or deadline <= 0 or now >= deadline:
            continue
        threshold = row.get('expiry_warning_seconds')
        if type(threshold) is not int or threshold < 0:
            threshold = SPACE_CREDENTIAL_EXPIRY_WARNING_SECONDS
        if deadline - now <= threshold:
            notify_credential_event(agent, 'expiring', row, extra=str(int(deadline)))


# LLM: 三要素文案：准确原因、未发生的副作用、可执行下一步（安全卡），不含秘密；error_code 用已注册码。
# 函数用途: 将解析失败转成结构化凭据错误。
def space_credential_error(selection: SpaceCredentialSelection, *, stage='credential_resolution',
                           effect_outcome='not_started') -> CredentialInputError:
    label = selection.target
    url_hint = selection.origin or ('https://<目标系统地址>' if selection.target_kind == 'alias' else selection.target)
    alias_hint = f', alias="{selection.alias or selection.target}"' if selection.target_kind == 'alias' else ''
    card = f'request_credentials(operation="request", url="{url_hint}"{alias_hint})'
    if selection.status == 'replaced':
        card = 'request_credentials(operation="list")'
        if selection.alias:
            message = f'凭据 {label} 已改名为 {selection.alias}，未使用旧卡。请改传 {selection.alias}，需要引用时用 {card} 查询。'
        else:
            message = f'凭据 {label} 已被替换，未使用旧卡。请用 {card} 查询当前可用的别名或引用。'
    elif selection.status == 'unconfigured':
        message = (f'本空间该系统凭据尚未配置 HTTP 认证方案（{label}）；本次未注入凭据。'
                   f'请对已有引用调用 request_credentials(operation="configure", ...) 后重试，或改用 run_command/scripts 读取原字段。')
    elif selection.status == 'unusable':
        message = (f'本空间该系统凭据均不可用（已被拒/已过期/已撤销）（{label}）；本次未使用任何凭据。'
                   f'请由本空间成员用 {card} 发送安全凭据卡更新，勿在聊天发送密码。')
    elif selection.status == 'disabled':
        message = '当前来源未启用空间凭据池（群需开启群共享凭据）；本次未使用任何凭据。请在支持的空间发起或由管理员开启。'
    else:
        message = (f'{MISSING_SPACE_CREDENTIAL_TEXT}（{label}）；本次未使用任何凭据。'
                   f'请由本空间成员用 {card} 发送安全凭据卡填写，勿在聊天发送密码。')
    diagnostic = {'reason': selection.status, 'target': label, 'target_kind': selection.target_kind,
                  'origin': selection.origin, 'alias': selection.alias, 'pool_scope': selection.pool_scope,
                  'card_guidance': card}
    return CredentialInputError('CREDENTIAL_INPUT_UNAVAILABLE', message, stage=stage, effect_outcome=effect_outcome,
                                diagnostic=diagnostic)


# LLM: 解析失败一律抛结构化错误，调用方据此 fail-fast；成功只返回宿主记录，引用之外的字段不得交给模型。
# 函数用途: 将显式 credential_target 解析成本空间当前应使用的凭据记录。
def require_space_credential(agent, target, *, consumer='any', explicit_ref='', authorize=True, scope=None,
                             binding_source='command'):
    if scope is None:
        scope = _current_scope(agent)
    selection = select_space_credential(agent, target, consumer=consumer, explicit_ref=explicit_ref,
                                        authorize=authorize, scope=scope, task_scope=subagent_credential_scope(agent, scope))
    if selection.status == 'not_granted':
        raise target_not_granted(selection.target, binding_source=binding_source, target_kind=selection.target_kind)
    if selection.status != 'selected':
        raise space_credential_error(selection)
    return selection


# LLM: 账本行只投影白名单标量与有界轨迹，不含账号、密文、请求头、备注或任意metadata。
# 函数用途: 生成 list/CLI 共用的一条空间凭据账本记录。
def ledger_entry(row, *, owner_home, replaced_by='', now=None) -> dict:
    from .task_credential_verification import read_credential_usage

    now = time.time() if now is None else now
    usage = read_credential_usage(owner_home, row['credential_ref'])
    consumers, seen = [], set()
    for item in reversed(usage):
        key = (item.get('job_id') or '', item.get('task_id') or '')
        if key in seen:
            continue
        seen.add(key)
        consumers.append({'task_id': item.get('task_id') or '', 'job_id': item.get('job_id') or '',
                          'last_at': item.get('last_at'), 'outcome': item.get('outcome'), 'consumer': item.get('consumer')})
    verification = row.get('verification_status') if row.get('verification_status') in ('unverified', 'verified', 'rejected') else 'unverified'
    return {
        'credential_ref': row['credential_ref'], 'origin': str(row.get('origin') or ''), 'alias': str(row.get('alias') or ''),
        'access_scope': str(row.get('access_scope') or 'task'),
        'submitter': str(row.get('submitter_actor_id') or ''), 'requester': str(row.get('actor_id') or ''),
        'submitted_at': row.get('submitted_at'),
        'last_verified_at': row.get('verified_at') if verification == 'verified' else None,
        'last_verification_at': row.get('verified_at'),
        'verification_status': verification,
        'effective_status': effective_credential_status(row, now=now, replaced_by=replaced_by),
        'status': str(row.get('status') or 'unknown'),
        'authentication': row.get('authentication') if row.get('authentication') in _KNOWN_AUTH else 'unknown',
        'expires_at': row.get('ready_expires_at') if row.get('status') != 'pending' else row.get('expires_at'),
        'replaces_ref': str(row.get('replaces_ref') or ''), 'replaced_by': replaced_by,
        'secret_present': bool(row.get('ciphertext') or row.get('session_ciphertext')),
        'recent_consumers': consumers[:8], 'usage_count': len(usage),
    }


# LLM: 账本按池成员与同目录旧task记录分开展示；只读，不写通知；坏记录只计数。
# 函数用途: 生成一个空间的完整安全账本（凭据、监控目标声明、通知外发箱）。
def space_ledger(owner_home, owner: dict, pool_scope: str) -> dict:
    from .task_credential_verification import (
        all_job_credential_targets,
        read_credential_notifications,
    )

    rows, unreadable = read_space_credential_rows(owner_home)
    members = pool_member_rows(owner_home, owner, pool_scope, rows) if pool_scope else []
    replaced = superseded_credentials(members)
    now = time.time()
    entries = [ledger_entry(row, owner_home=owner_home, replaced_by=replaced.get(row['credential_ref'], ''), now=now)
               for row in sorted(members, key=lambda item: (item.get('origin', ''), str(item.get('alias') or ''),
                                                              selection_key(item)))]
    notices = read_credential_notifications(owner_home)
    return {'schema': 'space-credential-ledger.v1', 'pool_scope': pool_scope, 'owner_id': str(owner.get('owner_id') or ''),
            'credentials': entries, 'job_targets': all_job_credential_targets(owner_home),
            'notifications': notices[-32:], 'unreadable': unreadable}


_URL_RE = re.compile(r"https?://[^\s'\"<>()\[\]{}|\\^`,;]+", re.IGNORECASE)


# LLM: 只做文本中的显式 http(s) URL 提取并规范origin；非法URL跳过，不猜主机名。
# 函数用途: 从命令或脚本输入文本中提取规范 origin 列表（保持出现顺序、去重）。
def origins_in_texts(texts) -> list[str]:
    from .task_credentials import credential_origin

    found: list[str] = []
    for text in texts:
        if not isinstance(text, str):
            continue
        for match in _URL_RE.finditer(text):
            try:
                origin = credential_origin(match.group(0).rstrip('.'))
            except ValueError:
                continue
            if origin not in found:
                found.append(origin)
    return found


# LLM: 显式 credential_target 每次执行重新解析（缺失即fail-fast）；隐式解析只在调用明确声明读取凭据文件/凭据时启用，
#   且仅当命令/输入中的URL或监控声明目标唯一命中本空间池时才附加，避免把秘密交给无关命令。
# 函数用途: 为 run_command/scripts 决定本次应携带的空间凭据，返回 (selection, facts) 或 (None, None)。
def resolve_execution_credential(credential_use, *, explicit_target=None, texts=(), declared_targets=(),
                                 consumption_declared=False, consumer='shell'):
    if explicit_target is not None:
        selection = credential_use.resolve_space_target(explicit_target, consumer=consumer)
        return selection, _execution_facts(selection, explicit_target, auto=False)
    if not consumption_declared:
        return None, None
    text_origins = origins_in_texts(texts)
    if credential_use.is_subagent:
        # 命令已指明站点时直接核验，不能因它未获授权而改用任务里的另一张卡。
        targets = text_origins or credential_use.job_credential_targets()
        if not targets:
            targets = credential_use.space_targets()[0]
        if len(targets) != 1:
            raise invalid_task_binding('命令需要凭据，当前任务无法唯一确定目标', binding_source='command')
        target = next(iter(targets))
        selection = credential_use.resolve_space_target(target, consumer=consumer)
        return selection, _execution_facts(selection, target, auto=True)
    pool_origins, pool_aliases = credential_use.space_targets()
    job_targets = list(credential_use.job_credential_targets() or ())
    candidates: list[str] = [origin for origin in text_origins if origin in pool_origins]
    if not candidates:
        for raw in [*declared_targets, *job_targets]:
            try:
                kind, value = parse_credential_target(raw)
            except CredentialInputError:
                continue
            if ((kind == 'origin' and value in pool_origins) or (kind == 'alias' and value in pool_aliases)) and value not in candidates:
                candidates.append(value)
    if len(candidates) > 1:
        raise CredentialInputError('TOOL_INVALID_ARGUMENTS',
                                   f'本次调用同时匹配本空间多个系统凭据（{", ".join(candidates[:4])}），未自动选择；'
                                   '请显式传 credential_target="<系统URL或别名>" 后重试。',
                                   stage='validation', diagnostic={'field': 'credential_target', 'candidates': candidates[:8]})
    if candidates:
        selection = credential_use.resolve_space_target(candidates[0], consumer=consumer)
        return selection, _execution_facts(selection, candidates[0], auto=True)
    unknown = [origin for origin in text_origins if origin not in pool_origins]
    for raw in [*declared_targets, *job_targets]:
        try:
            kind, value = parse_credential_target(raw)
        except CredentialInputError:
            continue
        if value not in unknown:
            unknown.append(value)
    if unknown:
        kind, value = parse_credential_target(unknown[0])
        raise space_credential_error(SpaceCredentialSelection('missing', kind, value, '',
                                                              origin=value if kind == 'origin' else '',
                                                              alias=value if kind == 'alias' else ''))
    raise CredentialInputError('TOOL_INVALID_ARGUMENTS',
                               '本次调用声明读取 MY_AGENT_CREDENTIAL_FILE，但未指明目标系统且无法从URL或监控声明唯一确定；'
                               '未解密、未启动。请传 credential_target="<系统URL或别名>"。',
                               stage='validation', diagnostic={'field': 'credential_target'})


# LLM: 事实只含opaque ref/目标/选择原因，无账号或秘密。
# 函数用途: 生成执行类工具的空间凭据解析事实。
def _execution_facts(selection, target, *, auto):
    return {'schema': 'credential-resolution.v1', 'credential_target': str(target), 'auto_resolved': bool(auto),
            'credential_ref': selection.credential_ref, 'selection_reason': selection.reason,
            'origin': selection.origin, 'alias': selection.alias, 'pool_scope': selection.pool_scope}
