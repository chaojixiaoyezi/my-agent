# LLM: 静默取消共用原输入退休实现，冷C只消费其真实输入服务末门，不新建Wake或恢复任务。
# 模块用途: 让原Agent和冷C保持相同的凭据取消回执及输入清理。
# LLM: 输入值与安全元数据分离；表单typed错误仅由原授权后的parser产生，configure仅从collected升级且已配置同三元组幂等、异配置返回结构化冲突。
# 模块用途: 校验原凭据卡与认证配置，群共享使用和管理保持分权，秘密只在原加密链保存。
from __future__ import annotations

from .task_credential_schema import CredentialValidationError

# LLM: 仅原卡授权后的parser可抛此类型；字段和文案来自固定枚举，不保存表单、URL或底层异常，HTTP与适配器须同步保留安全分类。
# 类用途: 把可改正的表单错误与身份、期限或任务失效分开，不读取或写入任何存储。
CREDENTIAL_FORM_ERROR_FIELDS: tuple[str, ...] = ("fields", "username", "secret", "target_url")
CREDENTIAL_FORM_ERROR_REASONS: tuple[str, ...] = (
    "missing", "empty", "type", "too_long", "newline", "unexpected", "invalid_url"
)

_DEFAULT_REASON = object()


class CredentialFormValidationError(ValueError):
    code = 'CREDENTIAL_FORM_INVALID'
    stage = 'form'

    # LLM: 调用方只传fields/username/secret/target_url固定枚举；未知值用固定错误拒绝，不复制参数到异常。
    # 函数用途: 保存安全字段、原因和对应提示，供HTTP返回可重试原卡的事实。
    def __init__(self, field: str, reason: str = _DEFAULT_REASON) -> None:
        if not isinstance(field, str) or field not in CREDENTIAL_FORM_ERROR_FIELDS:
            raise ValueError('表单错误字段无效')
        if reason is _DEFAULT_REASON:
            reason = 'invalid_url' if field == 'target_url' else 'empty'
        if not isinstance(reason, str) or reason not in CREDENTIAL_FORM_ERROR_REASONS:
            raise ValueError('表单错误字段无效')
        self.field = field
        self.reason = reason
        if field == 'username' and reason in {'missing', 'empty'}:
            msg = '请填写账号后重新提交原卡，请勿在聊天中发送密码。'
        elif field == 'secret' and reason in {'missing', 'empty'}:
            msg = '请填写密码或密钥后重新提交原卡，请勿在聊天中发送密码。'
        elif field == 'target_url' and reason in {'missing', 'empty'}:
            msg = '请填写目标链接后重新提交原卡，请勿在聊天中发送密码。'
        elif field == 'target_url' and reason == 'invalid_url':
            msg = '目标链接无效，请填写完整的 HTTP 或 HTTPS 链接后重新提交原卡，请勿在聊天中发送密码。'
        elif reason == 'newline':
            msg = '凭据字段不能包含换行符，请修改后重新提交原卡，请勿在聊天中发送密码。'
        elif reason == 'too_long':
            msg = '凭据字段超出长度上限，请修改后重新提交原卡，请勿在聊天中发送密码。'
        else:
            msg = '表单内容无效，请检查必填项和字段格式后重新提交原卡，请勿在聊天中发送密码。'
        self.message = msg
        super().__init__(self.message)


# LLM: 只接收原卡明确字段且必须由调用方先验授权；typed错误仅覆盖本次fields及新目标，既有目标错误不转表单错误，不泄露输入。
# 函数用途: 将提交拆成待加密秘密和可保存元数据；可改正的字段或新链接错误保留原待填卡。
def credential_submission_values(row, fields, origin_for):
    if not isinstance(fields, dict):
        raise CredentialFormValidationError('fields', 'type')
    optional = {'credential_name', 'credential_note'}
    cleaned = {
        k: v for k, v in fields.items()
        if k != '_credential_submit' and not (k in optional and v is None)
    }
    names = [field['name'] for field in row['fields']]
    name_set = set(names)
    needs_url = not row.get('target_url', row.get('origin'))
    allowed_keys = name_set | optional | {'target_url'}
    if set(cleaned) - allowed_keys:
        raise CredentialFormValidationError('fields', 'unexpected')
    required_keys = (['target_url'] if needs_url else []) + names
    for key in required_keys:
        err_field = key if key in CREDENTIAL_FORM_ERROR_FIELDS else 'fields'
        if key not in cleaned or cleaned[key] is None:
            raise CredentialFormValidationError(err_field, 'missing')
        if not isinstance(cleaned[key], str):
            raise CredentialFormValidationError(err_field, 'type')
        if key in {'username', 'target_url'}:
            if not cleaned[key].strip():
                raise CredentialFormValidationError(err_field, 'empty')
        else:
            if not cleaned[key]:
                raise CredentialFormValidationError(err_field, 'empty')
    for k, v in cleaned.items():
        err_field = k if k in CREDENTIAL_FORM_ERROR_FIELDS else 'fields'
        if not isinstance(v, str):
            raise CredentialFormValidationError(err_field, 'type')
        limit = 8192 if k in name_set else 2048
        if len(v) > limit:
            raise CredentialFormValidationError(err_field, 'too_long')
        if '\r' in v or '\n' in v:
            raise CredentialFormValidationError(err_field, 'newline')
    if needs_url:
        target = cleaned['target_url'].strip()
        try:
            origin = origin_for(target)
        except ValueError:
            raise CredentialFormValidationError('target_url', 'invalid_url') from None
    else:
        target = row.get('target_url', row['origin'])
        # 已绑定的地址来自原记录，损坏时不能把它当成本次可改的输入参数。
        try:
            origin = origin_for(target)
        except CredentialValidationError:
            raise ValueError('原凭据卡绑定的目标地址无效') from None
        if 'target_url' in cleaned:
            try:
                cleaned_origin = origin_for(cleaned['target_url'].strip())
                if cleaned_origin != origin:
                    raise CredentialFormValidationError('target_url', 'invalid_url')
            except ValueError:
                raise CredentialFormValidationError('target_url', 'invalid_url') from None
    metadata = {'target_url': target, 'origin': origin}
    metadata.update({name: cleaned[name] for name in optional if name in cleaned})
    return {name: cleaned[name] for name in names}, metadata


# LLM: 群成员提供权限来自可信运输事实，取消只终止本卡允许当前成员，覆盖仍限原请求人或既有提供者；不认表单姓名。
# 函数用途: 在写入凭据前核验当前提交者并返回应记账的飞书身份。
def credential_submitter(row, body):
    presentation = row.get('presentation', {})
    if presentation.get('kind') != 'group':
        return row['actor_id']
    submitter = body.get('submitter', {})
    actor = submitter.get('actor_id')
    if not actor or submitter.get('chat_id') != presentation['chat_id'] or submitter.get('current_group_member') is not True:
        raise ValueError('群凭据提交者无法核验')
    if body.get('decision') != 'cancel' and row.get('replaces_ref') and actor not in {row['actor_id'], row.get('previous_submitter_actor_id')}:
        raise ValueError('当前成员没有替换原凭据的权限')
    return actor


# LLM: 只按当前row构造已配置绑定的结构化错误，不读取存储、不复制秘密；错误码保持error_taxonomy已注册的绑定无效。
# 函数用途: 统一不同认证方案或不同auth_config/header_name时的文案与诊断，避免两条拒绝分支漂移。
def _credential_already_configured_error(row):
    from .task_credentials import CredentialInputError
    authentication = row['authentication']
    if authentication not in ('basic', 'bearer', 'header', 'login', 'signature'):
        return CredentialInputError('CREDENTIAL_BINDING_INVALID',
            'credential_ref 的认证方式无效，请重新申请凭据卡。', stage='record_management')
    return CredentialInputError(
        'CREDENTIAL_BINDING_INVALID',
        f"凭据已配置为 {authentication} 认证，可直接交 web_fetch。若需更改 authentication、auth_config 或 header_name，请用 update。",
        stage='record_management',
        effect_outcome='not_started',
        diagnostic={'reason': 'authentication_already_configured', 'current_authentication': authentication},
    )


# LLM: 只按当前row投影公开配置结果，不读取存储或秘密；already_configured 仅由幂等分支置真。
# 函数用途: 统一 configure 成功回执字段，避免两条返回分支漂移。
def _configured_credential_result(reference, row, *, already_configured=False):
    result = {'credential_ref': reference, 'status': row['status'], 'origin': row['origin'],
              'authentication': row['authentication'], 'authentication_configured': True,
              'verification_status': row.get('verification_status', 'unverified')}
    if already_configured:
        result['already_configured'] = True
    return result


# LLM: 配置仅供原请求人/实际提供者，群授权检查在锁外；锁内复读代次和授权事实，不因共享使用取得管理权；collected不是可配置目标，同方案重复configure幂等不写盘，已配置其他方案返回结构化绑定错误。
# 函数用途: 给已保存凭据绑定声明式认证，保持准确origin和原秘密字段，不在锁内请求飞书；已就绪的凭据直接复用，不改密文或代次。
def configure_credential(agent, reference, *, authentication, auth_config=None, header_name='Authorization'):
    from ..common.json_io import read_json_object_report
    from ..conversation.tool_approval_scope import (
        tool_approval_scope,
        tool_approval_scope_is_current,
    )
    from .task_credential_schema import (
        credential_auth_config,
        credential_fields,
        credential_header_name,
    )
    from .task_credentials import (
        CredentialInputError,
        _assert_credential_scope,
        _assert_credential_unchanged,
        _credential_mutation,
        _save_credential_row,
        credential_origin,
        credential_path,
    )
    current = getattr(agent, '_current_run_params', None)
    if current is None:
        raise CredentialValidationError('当前没有活动任务，请从原会话配置该 credential_ref。')
    scope = tool_approval_scope(agent, str(current.run_id or current.task_id))
    if not scope.active or not tool_approval_scope_is_current(agent, scope):
        raise CredentialValidationError('原任务执行已失效，请从原会话配置该 credential_ref。')
    path = credential_path(agent.home_paths.owner_home_dir, reference)
    observed = read_json_object_report(path, context='credentials.configure_preflight').payload
    _assert_credential_scope(agent, observed, scope, observed.get('origin', ''), operation='configure')
    with _credential_mutation(agent, path) as admission:
        row = read_json_object_report(path, context='credentials.configure').payload
        _assert_credential_unchanged(agent, observed, row, scope)
        if authentication == 'collected':
            raise CredentialInputError(
                'TOOL_INVALID_ARGUMENTS',
                'configure 的 authentication 须选 basic、bearer、header、signature 或 login，不能设为 collected。',
                stage='record_management',
                effect_outcome='not_started',
                diagnostic={'reason': 'authentication_target_collected'},
            )
        if row['authentication'] != 'collected':
            if row['authentication'] != authentication:
                raise _credential_already_configured_error(row)
            try:
                fields = credential_fields(authentication, row['fields'])
                config = credential_auth_config(authentication, auth_config, fields)
                normalized_header = credential_header_name(header_name)
            except (ValueError, KeyError, TypeError):
                raise _credential_already_configured_error(row) from None
            if row.get('auth_config', {}) == config and row.get('header_name', 'Authorization').lower() == normalized_header.lower():
                return _configured_credential_result(reference, row, already_configured=True)
            raise _credential_already_configured_error(row)
        fields = credential_fields(authentication, row['fields'])
        config = credential_auth_config(authentication, auth_config, fields)
        normalized_header = credential_header_name(header_name)
        if authentication == 'login' and credential_origin(config['url'], parameter='auth_config.url') != row['origin']:
            raise CredentialInputError(
                'CREDENTIAL_BINDING_INVALID',
                'auth_config.url 必须与原卡系统地址同源，请核对协议、主机和端口。',
                stage='record_management',
                effect_outcome='not_started',
                diagnostic={'reason': 'login_origin_mismatch'},
            )
        row.update(authentication=authentication, auth_config=config, header_name=normalized_header)
        _save_credential_row(admission, path, row)
    return _configured_credential_result(reference, row)


# LLM: 重发仅退休准确旧输入，不产生取消Wake；新代次沿原登记/截止账本，旧卡引用不再可提交。
# 函数用途: 在重发或精确取消后释放原待填输入槽并清理原截止调度，避免迟到或重复卡占住任务容量。
# LLM: 静默退休规则只保留一个实现，原Agent只提供原输入依赖，不改reissue/cancel的Wake语义。
# 函数用途: 沿原资源关闭准确待填卡。
def retire_credential_input(agent, previous):
    from ..conversation.input_dependencies import input_dependency_access
    return retire_credential_input_from_access(input_dependency_access(agent), previous)


# LLM: group更新只放开同群管理者的新任务，仍限原请求人/填写人并核原MAC；task继续同来源线程，不读取明文。
# 函数用途: 为原提供者重新收集凭据；调用方必须在凭据锁外执行，不能把共享使用当重发权限。
def assert_credential_reissue_scope(agent, row, scope):
    from dataclasses import asdict

    from ..conversation.im_tool_approval import approval_recipient
    from ..conversation.tool_approval_scope import tool_approval_scope_is_current
    from .owner_resolver import owner_identity_from_config
    from .task_credential_groups import require_task_reference

    if not row:
        raise CredentialValidationError('待更新的凭据不存在，请用 operation=list 核对 credential_ref。')
    if not scope.active or not tool_approval_scope_is_current(agent, scope):
        raise CredentialValidationError('当前重发请求执行已失效，请从原会话更新该 credential_ref。')
    owner = asdict(owner_identity_from_config(agent.config))
    channel, actor = approval_recipient(agent, scope)
    original_scope = row.get('scope', {})
    shared = row.get('access_scope') == 'group'
    cross_thread_allowed = row.get('access_scope') in {'group', 'owner'}
    if shared:
        from .task_credential_groups import group_credential_access
        group_credential_access(agent, row, scope, operation='update')
    if (row.get('owner') != owner or row.get('channel') != channel
            or actor not in {row.get('actor_id'), row.get('submitter_actor_id')}
            or not row.get('message_id') or not row.get('chat_id')):
        raise CredentialValidationError('无权重新收集此凭据，请用原申请人或填写人已收到的 credential_ref。')
    # 子代理scope.thread_id是child线程，比较原任务的canonical来源线程，而非展示线程。
    original, error = agent.conversation_store.tasks.load_report(original_scope.get('root_task_id', ''))
    current, current_error = agent.conversation_store.tasks.load_report(scope.root_task_id)
    if not cross_thread_allowed:
        if error or current_error or original is None or current is None or original.thread_id != current.thread_id:
            raise CredentialValidationError('凭据重发不属于原会话，请回到原会话更新该 credential_ref。')
    else:
        if current_error or current is None:
            raise CredentialValidationError('凭据重发不属于原会话，请在有效会话更新该 credential_ref。')
    assert_credential_record_signature(agent, row)
    require_task_reference(agent, scope, row)


def valid_browser_consumer_binding(value: object) -> bool:
    """校验原卡可选 browser_consumer 绑定的四字段结构，不读取安装库。"""
    import re

    if not isinstance(value, dict) or set(value) != {
        'installation_ref',
        'package_sha256',
        'activation_id',
        'tool',
    }:
        return False
    if value.get('tool') != 'fill':
        return False
    for digest_key in ('installation_ref', 'package_sha256'):
        digest = value.get(digest_key)
        if not isinstance(digest, str) or re.fullmatch(r'[0-9a-f]{64}', digest) is None:
            return False
    activation_id = value.get('activation_id')
    return (
        isinstance(activation_id, str)
        and 0 < len(activation_id) <= 128
        and '\r' not in activation_id
        and '\n' not in activation_id
    )


def verify_credential_row_signature_for_home(owner_home, row):
    """按 owner 私密目录的现有交互密钥核验凭据记录签名与可选消费者绑定，不创建密钥。"""
    import base64
    import hmac
    import json

    from .interaction_refs import interaction_key

    try:
        prefix, encoded, signature = row['reference'].split('.')
        raw = base64.b64decode(encoded + '=' * (-len(encoded) % 4), altchars=b'-_', validate=True)
        payload = json.loads(raw)
        expected = hmac.digest(interaction_key(owner_home), b'im-interaction-v1\0' + raw, 'sha256').hex()
        keys = ('owner', 'channel', 'actor_id', 'scope', 'credential_ref', 'expires_at')
        valid = isinstance(payload, dict) and prefix == 'ir1' and hmac.compare_digest(signature, expected) and payload.get('kind') == 'task_credential'
        valid = valid and all(payload.get(key) == row.get(key) for key in keys)
        valid = valid and payload.get('generation', 1) == row.get('generation', 1)
        valid = valid and payload.get('access_scope', 'task') == row.get('access_scope', 'task')
        if isinstance(payload, dict) and (row.get('schema_version') == 'task_credential.v2' or payload.get('schema_version') == 'task_credential.v2'):
            valid = valid and all(payload.get(k) == row.get(k) for k in ('schema_version', 'origin', 'collection_mode'))
        if isinstance(payload, dict) and ('alias' in row or 'alias' in payload):
            # 系统别名参与空间池解析，必须与宿主签名一致，防止改写记录把凭据挂到别的系统名下。
            valid = valid and payload.get('alias') == row.get('alias')
        if isinstance(payload, dict) and ('browser_consumer' in row or 'browser_consumer' in payload):
            valid = (
                valid
                and valid_browser_consumer_binding(row.get('browser_consumer'))
                and payload.get('browser_consumer') == row.get('browser_consumer')
            )
    except (KeyError, TypeError, ValueError, UnicodeError):
        valid = False
    if not valid:
        raise CredentialValidationError('原凭据卡身份无法核验，请核对 credential_ref 并重新申请有效卡片。')


# LLM: 只核原row的宿主MAC和完整身份，不解密、不读取模型字段、不改变授权；旧缺access_scope严格按task。
# 函数用途: 为更新及旧群卡显式共享复用同一原卡来源证明。
def assert_credential_record_signature(agent, row):
    verify_credential_row_signature_for_home(agent.home_paths.owner_home_dir, row)


# LLM: 只允许原群卡的原请求人/实际提供者显式升级，私聊不迁移；成员查询锁外、原row CAS锁内，不复制密文或放开管理权。
# 函数用途: 将已保存旧群任务凭据公开给本群助手，无须重新填写；调用方仍按原工具账审计。
def share_credential(agent, reference):
    from ..common.json_io import read_json_object_report
    from ..conversation.im_tool_approval import approval_recipient
    from ..conversation.tool_approval_scope import (
        tool_approval_scope,
        tool_approval_scope_is_current,
    )
    from .interaction_refs import sign_interaction_reference
    from .task_credential_groups import group_credential_access, require_task_reference
    from .task_credentials import (
        _assert_credential_unchanged,
        _credential_mutation,
        _save_credential_row,
        credential_path,
    )

    current = getattr(agent, '_current_run_params', None)
    if current is None:
        raise CredentialValidationError('当前任务无效，请从原群会话共享该 credential_ref。')
    scope = tool_approval_scope(agent, str(current.run_id or current.task_id))
    if not scope.active or not tool_approval_scope_is_current(agent, scope):
        raise CredentialValidationError('当前任务无效，请从原群会话共享该 credential_ref。')
    path = credential_path(agent.home_paths.owner_home_dir, reference)
    observed = read_json_object_report(path, context='credentials.share_preflight').payload
    if observed.get('status') != 'ready' or observed.get('presentation', {}).get('kind') != 'group':
        raise CredentialValidationError('只有已保存的原群卡凭据可供本群共享，请核对 credential_ref。')
    assert_credential_record_signature(agent, observed)
    require_task_reference(agent, scope, observed)
    group_credential_access(agent, {**observed, 'access_scope': 'group'}, scope, operation='share')
    import base64
    import json
    import time

    _, actor = approval_recipient(agent, scope)
    with _credential_mutation(agent, path) as admission:
        row = read_json_object_report(path, context='credentials.share').payload
        _assert_credential_unchanged(agent, observed, row, scope)
        if row.get('access_scope', 'task') not in {'task', 'group'}:
            raise CredentialValidationError('该 credential_ref 的使用范围无效，请选择本群的旧任务卡。')
        if row.get('access_scope') != 'group':
            encoded = row['reference'].split('.')[1]
            payload = json.loads(base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4)))
            payload['access_scope'] = 'group'
            row.update(access_scope='group', reference=sign_interaction_reference(agent.home_paths.owner_home_dir, payload),
                       shared_by=actor, shared_at=time.time())
            _save_credential_row(admission, path, row)
    return {'credential_ref': reference, 'origin': row['origin'], 'access_scope': 'group',
            'status': row['status'], 'verification_status': row.get('verification_status', 'unverified')}


# LLM: 原pending/cancelled输入原位退休；已结束等待片共用精确执行账收口，仍不造取消Wake或TaskLink终态，running/UNKNOWN保留。
# 函数用途: 为原Agent和冷C静默回收同卡输入。
def retire_credential_input_from_access(inputs, previous):
    import time

    input_id = previous.get('input_id',previous['credential_ref'])

    # LLM: 输入锁内只退休准确pending/cancelled卡输入并标resolution_delivery=retire；不覆盖ready，泛用取消不受此静默标记影响。
    # 函数用途: 在原输入记录上退休重发前的待填卡。
    def retire(row):
        return {**row,'status':'cancelled','armed':False,'resolved_at':row.get('resolved_at') or time.time(),'resolution_delivery':'retire'} if row and row['status'] in {'pending','cancelled'} else row

    inputs.mutate(input_id, retire)
    inputs.update_refs(previous['scope']['root_task_id'], input_id, remove=True)
    inputs.schedule(previous['scope']['root_task_id'])
    from ..conversation.task_run_closeout import settle_retired_input_run
    settle_retired_input_run(inputs, inputs.runtime_db, input_id)
