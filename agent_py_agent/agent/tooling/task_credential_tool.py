# LLM: 原工具元数据前置安全新卡与认证就绪说明，仍只作模型软上下文；实际填写人/群范围/送达由原宿主裁决，回执显式公开认证配置事实。
# 模块用途: 发现可复用的群凭据引用或明确请求新卡，保留原状态/输入等待/运输确认与结构化错误阶段；HTTP秘密只在原宿主注入。
from __future__ import annotations

import json
import logging

from ..capability.runtime_config_reload import capability_config_for_agent
from ..contracts.tool_input_schema import EXCLUSIVE_ARGUMENT_GROUPS_KEY, VALIDATION_HINT_KEY
from ..conversation.host_actor import HostActorError
from ..conversation.tool_approval_scope import ToolApprovalScopeUnavailable
from ..user_space.task_credential_schema import (
    ALIAS_HINT,
    EXPIRY_WARNING_HINT,
    TTL_HINT,
    CredentialValidationError,
)
from ..user_space.task_credential_storage import credential_stage, read_credential_row
from ..user_space.task_credentials import (
    CredentialCardOptions,
    CredentialInputError,
    credential_path,
    request_credential_card,
)
from .models import (
    BaseTool,
    EffectResolverPolicy,
    IdempotencyPolicy,
    TimeoutPolicy,
    ToolHandlerOutcome,
    ToolInputPolicy,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
)

_FIND_CONFLICT_HINT = 'find 按真实 url 查找，请移除 credential_ref。查询原引用保存状态请用 operation=status。'


# LLM: 工具始终绑定当前 owner Agent；开关在 capability 配置，运输确认只读宿主记录，失败/取消不能变成完成或聊天凭据收集。
# 类用途: 返回原授权候选、共享本人旧群卡或明确发新卡；管理权交原宿主，不等待、不调用模型、不公开秘密。
class RequestCredentialsTool(BaseTool):
    # LLM: 新卡与configure说明不改变注册/展开/Schema/运行策略；仅宿主confirmed可说送达，已声明认证方案无需再configure，原status/find/ref和权限保持。
    # 函数用途: 说明真实安全输入卡、认证就绪状态及凭据发现用法，避免用聊天表格代替宿主交互或对已就绪引用重复configure。
    def __init__(self,agent):
        self.agent = agent
        self.model_spec = ToolModelSpec(name='request_credentials', description=(
            '用真实安全卡收集秘密，禁止要求在普通聊天填写。发卡不访问目标。request常规账号密码用collection_mode=username_password。'
            'authentication=collected时url可由用户在卡片填。只有request_delivery.status=confirmed可称已发卡，waiting_input不等于已填或已保存。'
            '被拒按提示修正，保留url和access_scope，改范围先告知用户。'
            '有引用用 status 查状态。只有别名先用 list 看本空间账本，匹配后用 status 核实可用性。'
            '未获授权也不能判定不存在。只查询时不发卡、不申请、不展示账号内容。'
            'find按真实URL同源查找，复用非空的selected_credential_ref。空匹配不证明旧引用未填写。'
            '群、私聊、本机凭据池分开。个人有url默认owner，无url为task；群默认group，旧task卡仅按本人明确要求share。'
            'web_fetch自动匹配同源凭据，按有效引用、最近验证成功、最近提交选择。run_command用credential_target，scripts run用credentials，监控用credential_targets（URL或alias）。'
            '固定脚本用 agent_py_agent.runtime_sdk 的 credential_request(target, method, path_or_url)，collected 先 configure。'
            '无匹配或401拒绝才request。401记rejected并通知空间，403或不可达不判密码错误，均不自动换账号。'
            'collected可直接用于前台同步run_command或browser-lite.fill；交web_fetch前先configure。'
            'login可用preflight预取登录页；auth_config.body_encoding默认json，表单用form。'),
            input_schema={'type':'object','properties':{'url':{'type':'string','description':'find须提供真实目标URL，按同origin发现；不得编造占位URL代查已有引用，已有ref用status。'}, 'authentication':{'type':'string','enum':['collected','basic','bearer','header','login','signature'],'description':'认证注入方案枚举：collected安全保存原始秘密字段（可直接传给run_command的credential_ref、browser-lite的fill(credential_ref,field)，或configure后再交web_fetch）；basic/bearer/header/login/signature由宿主向同origin请求注入秘密。'},
            'collection_mode':{'type':'string','enum':['username_password','password'], 'description':'常规账号密码或仅密码使用本项；宿主自动生成相应秘密字段，以及缺失的目标链接、可选名称和备注。'},'header_name':{'type':'string','description':'HTTP认证请求头名称（默认Authorization；如authentication=header时可填X-API-Key等单行头名）。'},'job_id':{'type':'string','description':'可选。绑定当前请求者名下已存在定时监控任务的精确job_id。'},
            'fields':{'type':'array','description':'需要自定义秘密字段时才传；常规账号密码优先使用collection_mode。目标链接、可选名称和备注由宿主表单提供，不要在此重复声明。', 'items':{'type':'object','properties':{'name':{'type':'string','description':'字段名，如api_key，勿填秘密。'},'label':{'type':'string','description':'卡片字段标题。'}},'required':['name','label'],'additionalProperties':False}},
            'auth_config':{'type':'object','properties':{'body_encoding':{'type':'string','enum':['json','form'],'default':'json','description':'登录编码，默认json。'},
                'preflight':{'type':'object','description':'两步登录先GET同源url。用hidden_input（隐藏框名）、header（响应头名）或json_path（字段名数组）取令牌，随Cookie提交到body_field指定的字段。'}},
                'description':'勿填秘密。login填同源url、body_fields映射及cookies=true或token_path。signature填签名配置。'},'ttl_seconds':{
                VALIDATION_HINT_KEY:TTL_HINT.format(maximum=31536000),
                'type':'integer','minimum':0,'maximum':31536000,'anyOf':[{'maximum':0},{'minimum':60}],
                'description':'保存后有效秒数为 0 或 60 到 31536000 的整数。0 持续复用到认证拒绝或撤销。个人长期使用请保留 url 和 access_scope=owner，省略 ttl_seconds。不改变填写期限。'},
            'operation':{'type':'string','enum':['request','status','update','configure','revoke','list','find','share'],'description':'request发卡（默认）、find按URL查引用、list列已授权引用、status按引用查状态和别名、configure绑认证、update更新、share共享本人旧群卡、revoke撤销。'},'credential_ref':{'type':'string','description':'宿主返回的不透明引用，status必填，find不能携带。'},
            'credential_name':{'type':'string','description':'find可选名称筛选；名称只是查找元数据，不能扩大权限。'},
            'alias':{VALIDATION_HINT_KEY:ALIAS_HINT,'type':'string','pattern':'^[a-z0-9][a-z0-9._-]{0,63}$','description':'request/update可选系统别名（如ops-log-portal），任务可用credential_target按别名复用本空间凭据。'},
            'expiry_warning_seconds':{VALIDATION_HINT_KEY:EXPIRY_WARNING_HINT,'type':'integer','minimum':0,'maximum':31536000,'description':'可选：到期前多少秒提醒本空间管理员。'},
            'access_scope':{'type':'string','enum':['owner','group','task'],'description':'新卡使用范围；省略由原宿主决定：个人来源绑定URL时默认owner（本人跨任务同站点复用，无URL时为task），群新卡默认group本群共享。个人来源不能选group。'}},
            'anyOf':[
                {'properties':{'operation':{'enum':['list']}},'required':['operation']},
                {'properties':{'operation':{'enum':['find']},'url':{'minLength':1},'credential_ref':{'type':'string'}},'required':['operation','url'],EXCLUSIVE_ARGUMENT_GROUPS_KEY:[['url','credential_ref']],VALIDATION_HINT_KEY:_FIND_CONFLICT_HINT},
                {'properties':{'operation':{'enum':['request']}},'required':[]},
                {'properties':{'operation':{'enum':['update']}},'required':['operation','credential_ref']},
                {'properties':{'operation':{'enum':['configure']}},'required':['operation','credential_ref','authentication']},
                {'properties':{'operation':{'enum':['status','revoke','share']}},'required':['operation','credential_ref']},
            ],'additionalProperties':False},
            hints=ToolModelHints(category='orchestration',
                use_cases=('明确要新的账号密码、输入卡或安全表单时，用request申请宿主安全输入卡；默认仅收集可不传URL，发卡不访问网站，无须先找模板或历史。',
                    '已有引用查保存状态用status；find仅用于真实URL同origin发现，空匹配不能推断原引用未填写。',
                    'web_fetch会自动携带本空间同origin凭据；run_command用credential_target，scripts run用credentials指定系统URL或alias；需要显式引用时find目标URL，selected_credential_ref非空直接复用，无需发新卡；仅空间无该系统凭据或明确HTTP 401（rejected）才request。',
                    'HTTP表单登录站可在configure(authentication=login)时传auth_config.body_encoding=form；网页JS加密站或自定义脚本直接携同卡credential_ref走browser-lite.fill或run_command。',
                    '旧task群卡不会自动共享；用户明确要求共享本人旧群卡时才share，再find，无须重新填写；新增或换账号仍明确request。',
                    '401被拒后由本空间成员发新卡轮换（同人新卡自动替换旧卡）；403/不可达不判密码错误，不自动换账号重试。'),
                keywords=('凭据', '已保存账号', '群共享', '认证', 'credential', '复用账号', '账号密码', '输入卡', '安全表单', '凭据卡'),
                avoid_when=('不得索要或在工具参数中传密码、API Key明文，也不能从文件或记忆搜秘密。',
                    '不得用聊天表格或文本模板冒充安全输入卡；没有宿主confirmed回执不得声称已发卡，发卡成功也不等于用户已提交。',)))
        self.runtime_policy = ToolRuntimePolicy(effect_resolver=EffectResolverPolicy("mutating", by_parameter=(("operation", (("list", "read_only"), ("find", "read_only"))),)), promotes_task=True,
            idempotency_policy=IdempotencyPolicy(scope='operation'),timeout_policy=TimeoutPolicy(seconds=30),
            input_policy=ToolInputPolicy(internal_parameters=('__tool_call_id',), metadata_url_parameters=('url',)))

    @staticmethod
    def independent_input_request(params):
        """只声明独立的新申请。更新会替换原卡，不能越过等待边界。"""
        if params.get('operation', 'request') != 'request':
            return None
        from ..user_space.task_credential_groups import normalize_credential_alias

        try:
            alias = normalize_credential_alias(params.get('alias'))
        except CredentialValidationError:
            alias = ''
        return {'alias': alias} if alias else {}

    # LLM: 查询只转交宿主选择结果，不重排/不换账号；参数前置校验与既有引用动作分发分离，request/update公开认证配置状态，执行期绑定异常返回execution阶段结构化诊断。
    # 函数用途: 查找已授权凭据或明确管理/申请原卡；模型仅获安全摘要、引用、认证配置状态及准确状态，不读取秘密。
    def execute(self, params):
        config = capability_config_for_agent(self.agent)
        if config is None or not config.im_task_credentials_enabled:
            return _credential_error('TOOL_UNAVAILABLE', '当前未启用私人凭据输入，请先确认是否启用 im_task_credentials_enabled，勿在聊天中发送密码。')
        operation = params.get('operation', 'request')
        invalid = _invalid_operation_arguments(operation, params)
        if invalid is not None:
            return invalid
        try:
            handled = _dispatch_existing_credential_operation(self.agent, operation, params)
            if handled is not None:
                return handled
            reference, _scope = request_credential_card(self.agent, url=params.get('url'), authentication=params.get('authentication','collected'),
                header_name=params.get('header_name','Authorization'), job_id=params.get('job_id',''),
                call_id=str(params.get('__tool_call_id') or ''), options=CredentialCardOptions(fields=params.get('fields'),
                    auth_config=params.get('auth_config'), collection_mode=params.get('collection_mode','username_password'), ttl_seconds=params.get('ttl_seconds'),
                    refresh_ref=params['credential_ref'] if operation == 'update' else '',
                    alias=params.get('alias') or '', expiry_warning_seconds=params.get('expiry_warning_seconds'),
                    **({'access_scope': params['access_scope']} if 'access_scope' in params else {})))
            row = read_credential_row(credential_path(self.agent.home_paths.owner_home_dir, reference),
                stage='result_read', effect_outcome='unknown')
            missing = [key for key in ('origin', 'status', 'expires_at') if key not in row]
            if row.get('status') == 'pending' and not row.get('input_id'):
                missing.append('input_id')
            if missing:
                raise CredentialInputError('CREDENTIAL_RECORD_INVALID',
                    f'发卡后读取的记录缺少 {"、".join(missing)}，请先核对原操作，勿重复发卡。',
                    stage='result_read', effect_outcome='unknown')
            result = {'credential_ref': reference, 'origin': row['origin'], 'status': row['status'], 'expires_at': row.get('ready_expires_at', row['expires_at']),
                'authentication': row.get('authentication', 'collected'),
                'authentication_configured': row.get('authentication') in ('basic', 'bearer', 'header', 'signature', 'login'),
                'verification_status':row.get('verification_status','unverified'), 'replaces_ref':row.get('replaces_ref',''),
                'request_delivery': _request_delivery(row), 'access_scope': row.get('access_scope', 'task'),
                'alias': row.get('alias', '')}
            if result['access_scope'] == 'task':
                result['scope_notice'] = '仅限本次会话，监控和后续任务不能按系统复用。长期使用请提供系统 url 重新申请。'
            envelope = {'credential': result}
            if row['status'] == 'pending':
                result['status'] = 'waiting_input'
                envelope['input_dependency'] = {'input_id': row['input_id'], 'status': 'waiting_input', 'expires_at': row['expires_at'], 'verification_status':row.get('verification_status','unverified'), 'replaces_ref':row.get('replaces_ref','')}
                envelope['input_dependency']['request_delivery'] = result['request_delivery']
                for key in ('alias', 'origin', 'access_scope', 'scope_notice'):
                    if result.get(key):
                        envelope['input_dependency'][key] = result[key]
            return ToolHandlerOutcome('request_credentials', True, json.dumps(result, ensure_ascii=False), result_envelope=envelope)
        except ToolApprovalScopeUnavailable:
            return _credential_error('CREDENTIAL_TASK_NOT_ACTIVE', '当前任务执行范围不可用，未发送凭据卡，请从原会话重新发起。',
                stage='execution_scope', effect_outcome='not_started')
        except CredentialInputError as exc:
            exc.diagnostic['operation_id'] = str(params.get('__tool_call_id') or '')
            return _credential_error(exc.code, str(exc), stage=exc.stage, effect_outcome=exc.effect_outcome, diagnostic=exc.diagnostic)
        except ImportError:
            return _credential_error('CREDENTIAL_ENCRYPTION_UNAVAILABLE', '私人凭据加密依赖不可用，请管理员修复；勿在群里发送密码。')
        except (ValueError, KeyError) as exc:
            # 只公开宿主专用异常。普通 ValueError、KeyError 可能含完整地址、路径或秘密字段值。
            code = 'CREDENTIAL_BINDING_INVALID'
            if isinstance(exc, HostActorError):
                code = exc.error_code
                message = str(exc)
            elif isinstance(exc, CredentialValidationError):
                message = str(exc)
            elif isinstance(exc, KeyError):
                message = '凭据操作缺少必要记录字段，请在原会话用 operation=list 核对 credential_ref。'
            else:
                message = '凭据操作未通过宿主校验，请在原会话核对发起人和 operation，保留原 url 与 access_scope。'
            return _credential_error(code, message,
                stage='execution', effect_outcome='not_started',
                diagnostic={'operation': operation, 'exception_type': type(exc).__name__})
        except (OSError, RuntimeError) as exc:
            return _credential_error('CREDENTIAL_STORAGE_UNAVAILABLE', '凭据前置检查不可用，未发送卡片。',
                stage='preflight', effect_outcome='not_started', diagnostic={'exception_type': type(exc).__name__,
                    **({'errno': exc.errno} if isinstance(exc, OSError) and isinstance(exc.errno, int) else {})})


# LLM: 仅按声明检查模型参数组合，不读存储、不碰凭据；动作不在枚举内沿用原ValueError处理的绑定错误，缺参与find冲突保持原安全文案。
# 函数用途: 在副作用前返回参数错误回执，避免把缺参混报成发卡结果未知。
def _invalid_operation_arguments(operation, params):
    if operation not in ('request', 'update', 'status', 'revoke', 'configure', 'share', 'list', 'find'):
        return _credential_error('CREDENTIAL_BINDING_INVALID', 'operation 须选 request、update、status、revoke、configure、share、list 或 find。',
            stage='execution', effect_outcome='not_started',
            diagnostic={'exception_type': 'ValueError'})
    if operation == 'find' and 'credential_ref' in params:
        return _credential_error('TOOL_INVALID_ARGUMENTS',
            _FIND_CONFLICT_HINT)
    required = ('credential_ref',) if operation in {'status', 'revoke', 'configure', 'share'} else ()
    if operation == 'configure':
        required += ('authentication',)
    if operation == 'update':
        required += ('credential_ref',)
    if operation == 'find':
        required += ('url',)
    missing = [name for name in required if not isinstance(params.get(name), str) or not params[name].strip()]
    if missing:
        return _credential_error('TOOL_INVALID_ARGUMENTS', f'{operation} 请补充非空的 {"、".join(missing)}，未发送卡片。')
    return None


# LLM: 只分发已存在引用的管理动作，不新建卡；find/list转宿主选择，configure幂等与结构化错误由forms返回，status/revoke保留原副作用阶段。
# 函数用途: 让执行入口保持简短；request/update返回None交回原发卡路径，未知动作同样交回以便原错误处理拒绝。
def _dispatch_existing_credential_operation(agent, operation, params):
    from ..user_space.task_credentials import manage_credential
    if operation in {'list', 'find'}:
        try:
            from ..user_space.task_credential_groups import discover_owner_credentials
        except ImportError:
            discover_owner_credentials = None
        from ..user_space.task_credential_groups import discover_group_credentials

        requested_scope = params.get("access_scope", "")
        if requested_scope is None:
            requested_scope = ""
        if requested_scope not in ("", "owner", "group"):
            raise CredentialValidationError("find 和 list 的 access_scope 只支持 owner 或 group，查询任务卡请用 status 和 credential_ref。")

        home_paths = getattr(agent, "home_paths", None)
        owner_kind = getattr(home_paths, "owner_kind", "group")
        if requested_scope == "group" and owner_kind != "group":
            raise CredentialInputError(
                "CREDENTIAL_NOT_AUTHORIZED",
                "个人会话不能查询群共享凭据，查个人凭据请设 access_scope=owner。",
                stage="group_authorization",
                effect_outcome="not_started",
            )
        if requested_scope == "owner" and owner_kind == "group":
            raise CredentialInputError(
                "CREDENTIAL_NOT_AUTHORIZED",
                "群会话不能查询个人凭据，查本群凭据请设 access_scope=group。",
                stage="group_authorization",
                effect_outcome="not_started",
            )

        if owner_kind != "group" and discover_owner_credentials is not None:
            result = discover_owner_credentials(
                agent,
                url=params.get("url", ""),
                name=params.get("credential_name", ""),
                operation=operation,
            )
        else:
            result = discover_group_credentials(
                agent,
                url=params.get("url", ""),
                name=params.get("credential_name", ""),
                operation=operation,
            )
        return ToolHandlerOutcome(
            "request_credentials",
            True,
            json.dumps(result, ensure_ascii=False),
            result_envelope={"credential_discovery": result},
        )
    if operation == 'share':
        from ..user_space.task_credential_forms import share_credential
        result = share_credential(agent, params['credential_ref'])
        return ToolHandlerOutcome('request_credentials', True, json.dumps(result, ensure_ascii=False),
            result_envelope={'credential': result})
    if operation == 'configure':
        from ..user_space.task_credential_forms import configure_credential
        result = configure_credential(agent, params['credential_ref'], authentication=params.get('authentication'), auth_config=params.get('auth_config'), header_name=params.get('header_name','Authorization'))
        return ToolHandlerOutcome('request_credentials', True, json.dumps(result), result_envelope={'credential':result})
    if operation in {'status', 'revoke'}:
        with credential_stage('record_management', effect_outcome='not_started' if operation == 'status' else 'unknown'):
            result = manage_credential(agent, params['credential_ref'], operation=operation)
        return ToolHandlerOutcome('request_credentials', True, json.dumps(result), result_envelope={'credential': result})
    return None


# LLM: 只读已由原凭据宿主验证的记录，不接收模型参数；missing/非法状态一律 unknown，pending/armed 不证明卡片送达。
# 函数用途: 把原运输状态压成无消息标识、地址或表单值的公开事实，只有 confirmed 才表示平台已确认。
def _request_delivery(row):
    status = row.get('delivery_state')
    return {'status': status if isinstance(status, str) and status in {'not_started', 'started', 'unknown', 'confirmed'} else 'unknown'}


# LLM: 所有错误沿原 ToolHandlerOutcome 保留 code/stage/副作用及安全诊断；不复制自由异常文字、密钥或私有路径。
# 函数用途: 生成模型可理解的凭据失败回执，避免缺参或前置拒绝被混报成发卡结果未知。
def _credential_error(code, message, *, stage='preflight', effect_outcome='not_started', diagnostic=None):
    logging.getLogger(__name__).warning('credential_tool_failure code=%s stage=%s effect_outcome=%s diagnostic=%s',
        code, stage, effect_outcome, diagnostic or {})
    return ToolHandlerOutcome('request_credentials', False, message, error_code=code,
        effect_outcome=effect_outcome, result_envelope={'input_request_error': message,
            'credential_error': {'stage': stage, 'error_code': code, 'diagnostic': diagnostic or {}}})
