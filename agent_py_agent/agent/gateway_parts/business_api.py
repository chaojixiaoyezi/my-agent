"""统一业务边界。只适配原领域，不持有第二份任务、批准、执行或幂等账。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
from contextlib import ExitStack, contextmanager, nullcontext
from copy import copy
from dataclasses import asdict, dataclass, field, replace
from functools import lru_cache, partial
from pathlib import Path
from threading import Lock, RLock
from types import SimpleNamespace
from weakref import WeakSet, ref

from ..common.cancellation import ToolCancelled
from ..common.opaque_id import is_opaque_id
from ..contracts.diagnostics import redact_diagnostic_text
from ..conversation.background_agents import BackgroundAgentService
from ..conversation.business_access import BusinessActor, BusinessError, validate_result
from ..conversation.business_observability import (
    OBSERVATION_ACTIONS,
    BusinessObservationService,
    observation_request,
)
from ..conversation.business_spaces import BusinessSpaceService
from ..conversation.session_task_dispatch import SessionTaskDispatchError
from ..plugin_host.business_action_specs import (
    business_action_spec,
    business_action_specs,
    business_schema_bundle,
    standalone_schema,
)
from ..plugin_host.errors import HostAPIError
from ..plugin_host.schemas import thaw, validate_object
from ..tooling.models import (
    ApprovalPolicy,
    BaseTool,
    ConcurrencyPolicy,
    EffectResolverPolicy,
    IdempotencyPolicy,
    OutputPolicy,
    ResourceScopePolicy,
    SandboxPolicy,
    ToolRuntimePolicy,
)
from .read_views import ReadView, directory_stamp, register_gateway_read_view

_ISSUED = WeakSet()


# LLM: 冻结动作优先；扩展只解析独立注册器，不修改原冻结目录及能力发现。
# 函数用途: 给所有业务入口解析同一份规范动作与别名。
def resolve_business_action_spec(action):
    try:
        return business_action_spec(action)
    except HostAPIError as error:
        if error.code != 'UNSUPPORTED_ACTION':
            raise
    from .business_api_v13 import v13_action_spec
    return v13_action_spec(action)


# W2控制依赖准确owner的原运行库、创建门、进程/PTY清理与Gateway控制；被动组合只服务读与耐久排队。
_COMPLETE_HOST_ACTIONS = frozenset({
    'background_agents.suspend', 'background_agents.resume', 'background_agents.restore',
    'background_agents.retire', 'tasks.cancel', 'subagents.messages.send', 'subagents.cancel',
    'executions.cancel', 'workflows.run', 'workflow_runs.resume',
})


@dataclass(frozen=True, eq=False)
class BusinessCallContext:
    host: object = field(repr=False)
    owner_id: str
    subject_id: str
    authorize: object = field(repr=False)
    actor: object = field(default=None, repr=False)
    business_context: object = field(default=None, repr=False)
    actor_factory: object = field(default=None, repr=False)
    host_provider: object = field(default=None, repr=False)
    selected_space_id: str | None = None
    session_space_source: object = field(default=None, repr=False)
    content_authorizer: object = field(default=None, repr=False)

    def check(self, action, facts):
        if self not in _ISSUED or not callable(self.authorize):
            raise HostAPIError('CAPABILITY_DENIED', 403)
        if (self.owner_id != self.host.home_paths.owner_id
                or facts.get('owner_id', self.owner_id) != self.owner_id):
            raise HostAPIError('RESOURCE_NOT_FOUND', 404)
        if self.authorize(action, dict(facts)) is not True:
            raise HostAPIError('CAPABILITY_DENIED', 403)
        if action not in {'system.capabilities', 'model_profiles.list'} and not getattr(self.host.config, 'business_spaces_enabled', False):
            raise HostAPIError('HOST_NOT_READY', 503)
        return True


@dataclass(frozen=True)
class _NativeOwnerAuthorization:
    """原生入口的实时 owner 门。它的裁决不依赖逐行提供的记录 ID。"""

    verify: object = field(repr=False)
    channel: str = ''
    queue_attestor: object = field(default=None, repr=False)
    request_ports: object = field(default=None, repr=False)

    def __call__(self, action, facts):
        return self.verify(action, facts)


@dataclass(frozen=True)
class _NativeBusinessRequestPorts:
    business_session_list: object
    business_session_space: object
    business_session_submit: object
    business_native_admin: object


class _NativeBusinessRequestHost:
    """请求端口只随当前授权生存，其他端口沿用原 owner 宿主。"""

    def __init__(self, shared, ports):
        object.__setattr__(self, '_shared', shared)
        object.__setattr__(self, '_request_ports', ref(ports))

    def __getattr__(self, name):
        ports = self._request_ports()
        port = getattr(ports, name, None) if ports is not None else None
        return port if port is not None else getattr(self._shared, name)

    def __setattr__(self, name, value):
        setattr(self._shared, name, value)


def _native_request_port_unavailable():
    # 共享宿主声明端口已接线，实际执行仍须取当前请求的端口。
    raise HostAPIError('CAPABILITY_DENIED', 403)


def bind_business_context(host, *, authorize, subject_id='host', actor=None, business_context=None, actor_factory=None,
                          host_provider=None, selected_space_id=None):
    """仅可信宿主调用；JSON、复制DTO和展示allowed_actions都不能恢复此活跃身份。"""
    context = BusinessCallContext(host, host.home_paths.owner_id, subject_id, authorize, actor, business_context,
                                  actor_factory, host_provider, selected_space_id)
    _ISSUED.add(context)
    return context


# LLM: 此处只判断是否装配业务 Agent；调用时仍逐次租用并核对 owner。
# 函数用途: 报告本Gateway组合能否为W2控制提供准确owner完整宿主。
def complete_host_wired(server):
    return getattr(server, 'agent', None) is not None


# LLM: 调用方已完成原live授权并持ExitStack；main沿原Agent，其它owner经原池原子租用，已登记账号仍由原池拒绝。
#   已登记普通账号改由独立准入的受管签发器按启用账号/规范home/当前代次原子租用，不克隆管理员实例。
#   构造/容量/归属失败都在任何账本变更前收为HOST_NOT_READY/not_started，不把未开始的控制报成未知。
# 函数用途: 为一次业务控制取得准确owner完整宿主，并把租用交给调用方栈直至控制结束。
def owner_complete_host(server, owner, stack):
    from .managed_owner_runtime import managed_local_user_id, managed_owner_pool_for_agent
    from .request_worker import _resolve_request_agent_for_owner

    base = getattr(server, 'agent', None)
    if base is None:
        raise HostAPIError('HOST_NOT_READY', 503)
    try:
        if managed_local_user_id(base.home_paths.root, owner) is not None:
            return stack.enter_context(managed_owner_pool_for_agent(base).acquire_pinned(owner))
        return _resolve_request_agent_for_owner(base, owner, stack)
    except RuntimeError:
        raise HostAPIError('HOST_NOT_READY', 503) from None


# LLM: 仅资源不可见返回False，其它live授权或损坏异常继续中止整次披露。
# 函数用途: 为列表和事件复用原资源授权，而不把撤权当成空数据。
def _record_visible(context, action, facts):
    """逐记录过滤只隐藏范围拒绝；坏来源、停用与其它真实故障不冒充空集合。"""
    try:
        return context.check(action, facts)
    except HostAPIError as error:
        if error.status == 404:
            return False
        raise


class _BusinessBackgroundService(BackgroundAgentService):
    """只桥接W1真实空间读口；线程、CAS、任务与幂等仍归原W2。"""

    # LLM: 上下文只保留本次发行身份，不写共享服务或扩张原Actor权限；完整宿主只属本次控制，调用结束即丢弃。
    # 函数用途: 为当前业务调用装配原后台服务和同一实时授权口。
    def __init__(self, services, context, host=None, *, binding_id=None, action: str | None = None):
        self.binding_id = binding_id
        super().__init__(services.host if host is None else host)
        self.services = services
        self.complete_host = host
        # 控制宿主可能是受限owner配置；额度始终沿本Gateway管理员配置，不取普通owner可覆盖项。
        self.quota_config = services.host.config
        self.spaces = services.spaces
        self.call_context = context
        self.business_actor = services.actor(context)
        self._projected_space_access = (action in _BUSINESS_VIEW_ACTIONS
            and type(context.authorize) is _NativeOwnerAuthorization
            and type(self.spaces) is BusinessSpaceService
            and getattr(services.host, 'business_read_view', None) is not None)

    # LLM: 被动读取不构造Agent；运行详情只读同owner观察运行库，缺来源时沿原宿主路径失败而非伪报空闲。
    # 函数用途: 用规范只读RuntimeDB投影当前running claim的准确执行身份。
    def _execution_view(self, thread):
        runtime = getattr(self.services.projection, 'runtime', None)
        if self.complete_host is not None or runtime is None:
            return super()._execution_view(thread)
        return _projected_background_execution(self.store, runtime, thread)

    # LLM: R3只对新行调用；插件再次核原发行对象、两层创建范围和真实来源，原生元数据完全不变。
    # 函数用途: 为新建插件后台身份/总控附加原安装出处，不迁移、覆盖或重绑已有线程。
    def _thread_creation_metadata(self, *, actor, metadata: dict) -> dict:
        from ..plugin_host.business_action_specs import business_native_action
        from ..plugin_host.contracts import AuthorizedCall
        from ..plugin_host.conversations import read_context, thread_state

        authorized = self.call_context.actor
        if not isinstance(authorized, AuthorizedCall):
            return super()._thread_creation_metadata(actor=actor, metadata=metadata)
        current = read_context(authorized)
        self.call_context.check(business_native_action(authorized.call.action), thaw(authorized.call.payload))
        source = self._actor(actor)
        installation = authorized.binding.installation_ref
        if (current.owner_home.owner_id != actor.owner_id
                or thread_state(source).get('installation_ref') != installation
                or any(scope.get('created_by_installation') is not True for scope in
                    (authorized.binding.grant['threads'], authorized.resource_scope['threads']))):
            raise HostAPIError('CAPABILITY_DENIED', 403)
        return {**metadata, 'plugin_host_v2': {'installation_ref': installation,
            'revision': 1, 'workspace_ref': 'default'}}

    # LLM: 供继承的后台身份和派活入口复核空间；通道Actor守Owner门，业务Actor走真实空间读口，None直接保留无归属，不写空间或选择默认值。
    # 函数用途: 在Gateway适配层核实指定活跃空间，或接受明确的无归属。
    def _space(self, space_id, actor):
        self._actor(actor)
        if space_id is None:
            return None
        if self._projected_space_access:
            self.spaces.require_active_space_access(space_id, actor=self.business_actor)
            return None
        space = self.spaces.get(space_id, actor=self.business_actor)['space']
        if space['space_id'] != space_id or space['state'] != 'active':
            raise BusinessError('RESOURCE_NOT_FOUND')
        return space

    def _profile(self, requested=None):
        from ..settings.thread_model_selection import default_model_profile_id

        # 仅缺省选择可继承部署引用；显式坏引用继续由原模型目录拒绝，不新建档案。
        if requested is None and not default_model_profile_id(self.host) and getattr(self.host.config, 'model_backend', None):
            return 'default'
        return super()._profile(requested)

    # LLM: 直接取消和继承的退休取消共用当前发行上下文；逐条走原task grant与两端线程实时门。
    # 函数用途: 把本次业务授权接入原生取消闭包，不借祖先扩大目标范围。
    def cancel_task(self, task_id, *, actor, include_descendants=False):
        from ..conversation.session_messaging import cancel_owned_session_task

        task, _ = self._owned_task(task_id, actor)
        return cancel_owned_session_task(self.host, task, include_descendants=include_descendants,
            authorize_task=lambda canonical_task: self.call_context.check('tasks.cancel',
                {'owner_id': self.call_context.owner_id, 'task_id': canonical_task.task_id,
                 **{key: (canonical_task.metadata.get('business_context') or {}).get(key)
                    for key in ('space_id', 'project_ref')}}))

    # LLM: 单次原派发失败仍携原outcome/身份；不解析异常文字，也不重派可能已发表的任务。
    # 函数用途: 把准确业务上下文接入原SessionTask派发，并保留未知回执。
    def _dispatch_locked(self, request, target, *, actor, idempotency_key, origin_task_id, execution_profile=None):
        from ..capability.config import CapabilityConfig
        from ..capability.runtime_config_reload import capability_config_for_agent
        from ..conversation.background_team_lifecycle import background_identity_allows_work
        from ..conversation.business_context import resolve_business_context
        from ..conversation.business_contracts import BusinessContextIntent
        from ..conversation.session_task_dispatch import (
            SessionTaskDispatchPlan,
            _task_dedupe_key,
            dispatch_session_task,
            session_task_pair_limit_error,
        )

        # 两种actor各守其门：W2核通道线程，W1解析空间；不把通道DTO伪装成BusinessActor。
        self._actor(actor)
        self._space(request['space_id'], actor)
        config = capability_config_for_agent(self.host) or CapabilityConfig()
        plan = SessionTaskDispatchPlan(actor.source_thread_id, target.thread_id, request['instruction'],
            origin_task_id, self._operation_key(actor, idempotency_key))
        previous = self.store.session_tasks.find_by_dedupe_key(_task_dedupe_key(plan))
        if previous is None:
            self._validate_dispatch_project(request, actor)
        if not origin_task_id:
            context = getattr(getattr(self.host, '_current_run_params', None), 'business_context', None)
            plan = replace(plan, origin_task_id=previous.origin_task_id if previous is not None
                           else context.task_id if context is not None else '')
        if previous is None and not background_identity_allows_work(target):
            raise BusinessError('AGENT_NOT_AVAILABLE', details={
                'field': 'params.agent_id', 'reason': '目标身份不接受新任务，任务尚未派发',
                'retry_same_arguments': False,
                'next_action': '调用 background_agents.list 选择可用目标后重新派发'})
        if previous is None and (failure := session_task_pair_limit_error(
                self.host, plan.sender_thread_id, plan.target_thread_id, config)):
            raise BusinessError(failure.error_code, details={
                'reason': '会话对配额已达上限，任务尚未派发', 'retry_same_arguments': False,
                'next_action': '等待配额窗口恢复后再派发；不要立即重复调用'})
        intent = BusinessContextIntent(actor.owner_id, request['space_id'], request.get('project_ref'), self.binding_id)

        # LLM: 由原SessionTask派发器仅在首次创建时调用；以本次业务Actor只读解析准确task_id的上下文，None显式无归属，不把通道DTO当业务授权或重算重放选择。
        # 函数用途: 为Gateway派活提供与原任务同次冻结的业务上下文。
        def factory(task_id):
            return resolve_business_context(actor=self.business_actor, task_id=task_id,
                requested_space_id=intent.requested_space_id, project_ref=intent.project_ref,
                binding_id=intent.binding_id, requested_method_refs=intent.requested_method_refs,
                requested_asset_version_refs=intent.requested_asset_version_refs,
                unassigned=intent.requested_space_id is None)

        from ..conversation.execution_threads import EXECUTION_ORIGIN_KEY

        outcome = dispatch_session_task(self.host, plan, target, config, count_pair=previous is None,
            host_channel_actor=(actor if isinstance(target.metadata.get(EXECUTION_ORIGIN_KEY), dict)
                                and target.metadata[EXECUTION_ORIGIN_KEY].get('kind') == 'delegated' else None),
            business_context_intent=intent, business_context_factory=factory,
            **({'execution_profile': execution_profile} if execution_profile is not None else {}))
        if not outcome.ok:
            raise SessionTaskDispatchError(outcome)
        return json.loads(outcome.output)


class _BackgroundPort:
    """每次调用新建领域适配值，禁止缓存上次HTTP调用者的actor或授权回调。"""

    def __init__(self, services):
        self.services = services

    # LLM: 工厂只来自已发行宿主上下文；即便actor保留AuthorizedCall，也必须选真实W2身份，不放宽原_actor。
    #   控制在原live授权后经调用局部提供者取准确owner完整宿主，租用跨整个控制并在所有退出路径释放。
    # 函数用途: 使用准确通道身份调用原W2，并按同一实时资源谓词过滤列表中的记录。
    def execute(self, action, params, *, actor=None, context=None, expected_revision=None, idempotency_key=''):
        if type(context) is not BusinessCallContext or context not in _ISSUED:
            raise BusinessError('ACTOR_REQUIRED')
        facts = {'owner_id': self.services.owner_id, **params}
        context.check(action, facts)
        with ExitStack() as stack:
            host = None
            if action in _COMPLETE_HOST_ACTIONS:
                host = self._complete_host(context, stack)
                # 构造或等待租用可能跨越撤权；任何账本变更前按同一原授权再核一次。
                context.check(action, facts)
            if callable(context.actor_factory):
                actor = context.actor_factory(action)
            service = _BusinessBackgroundService(self.services, context, host=host, action=action)
            call_entered = False
            try:
                service._actor(actor)
                projected = (action in _BUSINESS_VIEW_ACTIONS
                    and getattr(self.services.host, 'business_read_view', None) is not None)
                target_id = None
                if 'agent_id' in params:
                    # 仅在明确只读的身份/目标预检边界将拒绝归为未执行。
                    target = service._thread(params['agent_id'], actor, **({'projection_only': True} if projected else {}))
                    if projected:
                        target_id = target.thread_id
                call_entered = True
                if service._projected_space_access:
                    projection = _BusinessRosterProjection(service, actor)
                    result = _business_view_call(self.services, service, action, params, actor,
                        partial(projection.read, action), target_id=target_id, preflight_space=service._space)
                else:
                    result = self._call(service, action, params, actor, expected_revision, idempotency_key,
                        projected=projected)
                if business_action_specs()[action].metadata['effect'] != 'read':
                    _note_business_write(service, actor, action=action, result=result)
                if action == 'background_agents.list' and type(context.authorize) is not _NativeOwnerAuthorization:
                    result = {**result, 'items': [row for row in result['items']
                        if _record_visible(context, action, {'agent_id': row['agent_id']})]}
                elif action == 'background_agents.get':
                    result = {**result, 'pending_tasks': [row for row in result['pending_tasks']
                        if _record_visible(context, action, {'task_id': row['task_id']})]}
                    current = result.get('current_execution')
                    if current is not None and not _record_visible(context, action, current):
                        result = {**result, 'current_execution': None}
                return result
            except (KeyError, FileNotFoundError) as error:
                if call_entered and business_action_specs()[action].metadata['effect'] != 'read':
                    raise
                raise BusinessError('RESOURCE_NOT_FOUND', details={
                    'reason': '当前授权范围内未找到目标，业务变更尚未开始',
                    'retry_same_arguments': False,
                    'next_action': '在原会话调用对应 list 动作取得当前可见目标编号后再调用'}) from error
            except PermissionError as error:
                if call_entered and business_action_specs()[action].metadata['effect'] != 'read':
                    raise
                raise BusinessError('BUSINESS_ACCESS_DENIED', details={
                    'reason': '发送者或目标未通过当前用户、目标类型或空间授权核验，业务变更尚未开始',
                    'retry_same_arguments': False,
                    'next_action': '在原会话调用 background_agents.list 选择可见的后台身份；不要改写身份或重试无权目标'}) from error

    # LLM: 无提供者表示可信组合根直接给出的就是owner自身宿主；提供者只能给出同owner、同home、同规范Store的实例。
    #   只有配置投影而无自有Store的组合对象没有独立运行时，沿原规范组合执行；未接线或归属漂移在变更前拒绝。
    # 函数用途: 取得并核验一次控制所用的准确owner完整宿主，返回None表示沿用原组合宿主。
    def _complete_host(self, context, stack):
        if not self.services.complete_host_wired:
            raise HostAPIError('HOST_NOT_READY', 503)
        if not callable(context.host_provider):
            return None
        host = context.host_provider(stack)
        store = getattr(host, 'conversation_store', None)
        if store is None:
            return None
        paths = getattr(host, 'home_paths', None)
        expected = getattr(getattr(self.services.host, 'conversation_store', None), 'storage', None)
        if (getattr(paths, 'owner_id', None) != self.services.owner_id
                or Path(paths.owner_home_dir).resolve() != self.services.owner_home
                or expected is None or Path(store.storage.root).resolve() != Path(expected.root).resolve()):
            raise HostAPIError('HOST_NOT_READY', 503)
        return host

    def _call(self, service, action, params, actor, revision, key, *, projected=False):
        options = {'actor': actor, 'idempotency_key': key}
        if action == 'controllers.get':
            return service.get_controller(actor=actor)
        if action == 'controllers.ensure':
            return service.ensure_controller(actor=actor)
        methods = {'background_agents.create': service.create, 'tasks.submit': service.submit,
                   'tasks.assign': service.assign, 'tasks.follow_up': service.follow_up}
        if action in methods:
            return methods[action](params, **options)
        if action == 'background_agents.list':
            return service.list(params, actor=actor, **({'projection_only': True} if projected else {}))
        if action == 'background_agents.get':
            return service.get(params['agent_id'], actor=actor, **({'projection_only': True} if projected else {}))
        if action == 'background_agents.update':
            return service.update(params['agent_id'], {name: value for name, value in params.items() if name != 'agent_id'},
                expected_revision=revision, **options)
        if action in {'background_agents.suspend', 'background_agents.resume', 'background_agents.retire', 'background_agents.restore'}:
            return service.transition(params['agent_id'], action.rsplit('.', 1)[1], expected_revision=revision,
                disposition=params.get('disposition', 'drain'), handoff_agent_id=params.get('handoff_agent_id'), **options)
        if action == 'background_agents.model.get':
            return service.get_model(params['agent_id'], actor=actor)
        if action == 'background_agents.model.set':
            return service.set_model(params['agent_id'], params['model_profile_id'], expected_revision=revision, **options)
        if action == 'tasks.cancel':
            return service.cancel_task(params['task_id'], actor=actor, include_descendants=params['include_descendants'])
        # 这些端口依赖准确执行身份；不在本层制造子代理、run或任务快照。
        from ..conversation.background_agents import cancel_business_execution
        from ..conversation.session_messaging import (
            control_business_subagent,
            queue_owned_background_message,
        )

        if action == 'background_agents.messages.send':
            target = service._thread(params['agent_id'], actor)
            if params.get('reply_to_message_id'):
                message, errors = service.store.messages.by_id_report(target.thread_id, params['reply_to_message_id'])
                if errors or message is None or message.thread_id != target.thread_id:
                    raise BusinessError('RESOURCE_NOT_FOUND')
            return queue_owned_background_message(service.host, actor=actor, target=target, text=params['text'],
                input_kind=params['input_kind'], operation_key=service._operation_key(actor, key))
        if action in {'subagents.messages.send', 'subagents.cancel'}:
            return control_business_subagent(service.host, service, action, params, **options)
        if action == 'executions.cancel':
            return cancel_business_execution(service.host, service, params, actor=actor)
        raise HostAPIError('UNSUPPORTED_ACTION')


# LLM: 显式宿主端口优先；否则只复用同一Owner已登记WorkflowsTool的owner绑定引擎，并配显式签名的运行上下文工厂。
#   找不到同Owner引擎时两者都缺，workflows.run如实HOST_NOT_READY；不造无状态引擎，也不把主Owner引擎借给别的Owner。
# 函数用途: 为原生/插件/工具业务组合取得工作流运行端口。
def workflow_run_ports(host, source=None):
    source = workflow_port_source(host) if source is None else source
    if source[0] == 'explicit':
        if not callable(source[1]) or not callable(source[2]):
            # 显式接线缺一不是匿名运行许可；保留explicit来源，不能借登记回退补另一半。
            return None, None
        return source[1], source[2]
    if source[0] == 'registry':
        from ..workflows.business_scope import WorkflowRunContextFactory
        return source[1]._business_engine, WorkflowRunContextFactory()
    return None, None


# LLM: 端口来源以稳定对象身份表示：显式端口取宿主属性对象本身（缺一仍按显式且如实未就绪），登记回退取同owner的
#   WorkflowsTool实例；不以每次取属性新建的绑定方法作身份（G5a-R2）。只读，不创建引擎。
# 函数用途: 给原生业务服务缓存判定工作流运行端口来源是否变化。
def workflow_port_source(host):
    engine_factory = getattr(host, 'workflow_engine_factory', None)
    context_provider = getattr(host, 'business_context_provider', None)
    if engine_factory is not None or context_provider is not None:
        return ('explicit', engine_factory, context_provider)
    from ..tooling.workflows_tool import WorkflowsTool
    registry = getattr(getattr(host, 'tools', None), 'tools', None)
    tool = registry.get('workflows') if isinstance(registry, dict) else None
    home = getattr(host, 'home_paths', None)
    if (not isinstance(tool, WorkflowsTool) or home is None
            or tool.owner_home.resolve() != Path(home.owner_home_dir).resolve()):
        return ('none',)
    return ('registry', tool)


# 函数用途: 按标签相等与端口对象同一判定两次来源是否相同。
def _same_port_source(previous, current):
    return (isinstance(previous, tuple) and len(previous) == len(current) and previous[0] == current[0]
            and all(old is new for old, new in zip(previous[1:], current[1:])))


class BusinessServices:
    """静态选择原服务。可选端口由组合根注入，绝不从payload或任意函数名加载。"""
    # LLM: 只绑定当前owner原Store与规范只读库；功能关闭不探测观察来源，显式端口不替换，不缓存actor。
    # 函数用途: 按canonical owner-home装配同一owner的业务查询和事件来源。
    def __init__(self, host, *, spaces=None, workflows=None, background=None, capabilities=None, projection=None, subscriptions=None):
        self.host = host
        self.owner_id = host.home_paths.owner_id
        self.owner_home = Path(host.home_paths.owner_home_dir).resolve()
        self._spaces = spaces
        self._default_spaces = spaces is None
        self._subscriptions = subscriptions
        self._default_subscriptions = None
        if workflows is None:
            from ..workflows.business_scope import WorkflowScopeService
            engine_factory, context_provider = workflow_run_ports(host)
            wf_reader = getattr(host, 'business_workflow_reference_reader', None)
            if wf_reader is None and hasattr(host, 'business_reference_reader'):
                legacy_reader = host.business_reference_reader
                if callable(legacy_reader):
                    from .business_host_ports import _inspect_callable_arity
                    if _inspect_callable_arity(legacy_reader) == 1:
                        wf_reader = legacy_reader
            if wf_reader is None:
                # 默认宿主也读取原引用事实源；未知覆盖仍由回收门拒绝。
                from .business_host_ports import build_default_business_workflow_reference_reader
                wf_reader = build_default_business_workflow_reference_reader(host)
            agent_steps_port = getattr(host, 'workflow_agent_steps', None)
            if agent_steps_port is None and getattr(host, '_business_host_ports_wired', False):
                from .business_host_ports import build_default_workflow_agent_steps
                agent_steps_port = build_default_workflow_agent_steps(host)
            governance = getattr(host, 'business_governance', None)
            if governance is None:
                from .business_host_ports import build_default_workflow_governance
                governance = build_default_workflow_governance(host)
            workflows = WorkflowScopeService(self.owner_home, owner_id=self.owner_id,
                authorize=lambda actor, action, ref: actor.authorize(action, {'workflow_ref': ref}),
                reference_reader=wf_reader,
                context_provider=context_provider,
                agent_steps=agent_steps_port,
                governance=governance,
                engine_factory=engine_factory)
        self.workflows = workflows
        self.background = background if background is not None else getattr(host, 'business_background', None)
        self._capabilities = capabilities if capabilities is not None else getattr(host, 'business_capabilities', None)
        self._default_capabilities = self._capabilities is None
        self.projection = projection if projection is not None else getattr(host, 'business_projection', None)
        self._default_projection = self.projection is None
        self._native_observation_readers_ready = False
        self.approvals = getattr(host, 'business_approval_decider', None)
        # 被动组合由组合根声明完整宿主接线；直接传入的宿主本身即owner宿主。
        self.complete_host_wired = bool(getattr(host, 'business_complete_host_wired', True))
        self._prepare_live_ports()

    # LLM: 默认领域服务保持同一实例及游标签名，启用值每次取当前宿主配置；显式注入端口不被覆盖。
    # 函数用途: 在请求使用原空间服务时同步开关，不重建业务服务或另存配置快照。
    @property
    def spaces(self):
        if self._default_spaces:
            enabled = bool(getattr(self.host.config, 'business_spaces_enabled', False))
            if self._spaces is None:
                space_resolver = getattr(self.host, 'business_space_reference_resolver', None)
                if space_resolver is None and hasattr(self.host, 'business_reference_reader'):
                    legacy_reader = self.host.business_reference_reader
                    if callable(legacy_reader):
                        from .business_host_ports import _inspect_callable_arity
                        if _inspect_callable_arity(legacy_reader) >= 3:
                            space_resolver = legacy_reader
                from .business_host_ports import build_default_business_package_reference_resolver
                self._spaces = BusinessSpaceService(self.owner_home, owner_id=self.owner_id, enabled=enabled,
                    reference_resolver=space_resolver,
                    package_reference_resolver=build_default_business_package_reference_resolver(self.host),
                    active_references=getattr(self.host, 'business_active_references', None),
                    governance=getattr(self.host, 'business_governance', None),
                    conversation_store=getattr(self.host, 'conversation_store', None))
            else:
                self._spaces.enabled = enabled
        return self._spaces

    @spaces.setter
    def spaces(self, value):
        self._spaces, self._default_spaces = value, False

    @property
    def capabilities(self):
        """默认只读端口随当前开关懒接线；关闭不探测，重开复用，显式端口不替换。"""
        if self._default_capabilities:
            if not bool(getattr(self.host.config, 'business_spaces_enabled', False)):
                return None
            if self._capabilities is None:
                from ..capability.business_capabilities import BusinessCapabilityService
                self._capabilities = BusinessCapabilityService(self.host)
        return self._capabilities

    @capabilities.setter
    def capabilities(self, value):
        self._capabilities, self._default_capabilities = value, False

    @property
    def subscriptions(self):
        """复用原订阅catalog；未绑定来源时只开放列表，不制造连接或授予来源权限。"""
        from ..conversation.managed_subscriptions import ManagedSubscriptionService

        service = self._subscriptions
        if service is None:
            factory = getattr(self.host, 'business_subscriptions', None)
            if factory is None:
                catalog = self.spaces
                if self._default_subscriptions is None or self._default_subscriptions.catalog is not catalog:
                    from .native_subscription_source import native_subscription_service

                    self._default_subscriptions = (native_subscription_service(self.host, catalog, workflows=self.workflows)
                        if callable(catalog.reference_resolver) else ManagedSubscriptionService(catalog))
                service = self._default_subscriptions
            elif callable(factory):
                service = factory(self.owner_id)
        if (not isinstance(service, ManagedSubscriptionService) or service.owner_id != self.owner_id
                or service.catalog.owner_id != self.owner_id
                or service.catalog.owner_root.resolve() != self.owner_home):
            return None
        return service

    # LLM: 关闭时不探测来源；首次启用只装配原缺失端口，保留显式注入和已有投影身份。
    # 函数用途: 让冷启动时关闭的服务在下一次启用请求中补齐默认只读端口。
    def _prepare_live_ports(self):
        if not self.spaces.enabled or getattr(self.host, 'conversation_store', None) is None:
            return
        if self.background is None:
            self.background = _BackgroundPort(self)
        if self.projection is None:
            from ..observability.concurrency_metrics import owner_model_activity_provider
            from ..runtime_db.repository import RuntimeRepository
            from ..runtime_db.schema import runtime_db_path
            from .business_api_v13_readers import (
                DefaultBusinessObservationService,
                default_observation_readers,
            )

            runtime = RuntimeRepository(runtime_db_path(self.owner_home), read_only=True)
            resource_provider = getattr(self.host, '_business_model_activity_provider', None)
            if resource_provider is None:
                resource_provider = owner_model_activity_provider(self.owner_home, self.owner_id)
            readers = {}
            if getattr(self.host, 'native_observation_readers_provider', None) is None:
                readers = default_observation_readers(self.owner_home, self.owner_id, self.host.conversation_store,
                    runtime, resource_provider=resource_provider,
                    workspace_task_path_template=getattr(self.host.config, 'workspace_task_path_template', None))
            self.projection = DefaultBusinessObservationService(self.owner_home, owner_id=self.owner_id,
                store=self.host.conversation_store, runtime=runtime, readers=readers,
                projection_only=getattr(self.host, 'business_read_view', None) is not None)

    def refresh_observation_readers(self):
        if not bool(getattr(self.host.config, 'business_spaces_enabled', False)):
            return
        self._prepare_live_ports()
        if self._default_projection and isinstance(self.projection, BusinessObservationService):
            from ..observability.concurrency_metrics import owner_model_activity_provider
            from .business_api_v13_readers import default_observation_readers

            host, projection = self.host, self.projection
            resource_provider = getattr(host, '_business_model_activity_provider', None)
            if resource_provider is None:
                resource_provider = owner_model_activity_provider(self.owner_home, self.owner_id)
            readers = default_observation_readers(self.owner_home, self.owner_id,
                projection.store, projection.runtime, resource_provider=resource_provider,
                workspace_task_path_template=getattr(host.config, 'workspace_task_path_template', None))
            provider = getattr(host, 'native_observation_readers_provider', None)
            if callable(provider):
                readers.update(provider())
            projection.readers = readers
            self._native_observation_readers_ready = callable(provider)

    def _refresh_native_observation_if_needed(self):
        if (self._default_projection and not self._native_observation_readers_ready
                and callable(getattr(self.host, 'native_observation_readers_provider', None))):
            self.refresh_observation_readers()

    @property
    def observation(self):
        """查询与 stream 使用同一个原观察口；只有实际用到该口才检查来源。"""
        self._refresh_native_observation_if_needed()
        return self.projection

    def _refresh_native_usage_readers(self, projection):
        from ..observability.concurrency_metrics import owner_model_activity_provider
        from .business_api_v13_readers import (
            default_observation_readers,
            indexed_usage_source_exists,
        )

        if (callable(projection.readers.get('resource_usage'))
                and not indexed_usage_source_exists(projection.store)):
            return
        provider = getattr(self.host, '_business_model_activity_provider', None)
        if provider is None:
            provider = owner_model_activity_provider(self.owner_home, self.owner_id)
        if provider is None:
            return
        readers = default_observation_readers(self.owner_home, self.owner_id, projection.store,
            projection.runtime, resource_provider=provider, usage_only=True)
        projection.readers.update(readers)

    def _observation_ready(self, action):
        projection = self.projection
        if not callable(getattr(projection, 'query', None)):
            return False
        if not isinstance(projection, BusinessObservationService):
            return True  # 显式宿主注入的端口保留自身合同。
        if action not in OBSERVATION_ACTIONS:
            return False
        source = {'tool_calls.list': 'tool_calls', 'artifacts.list': 'artifacts',
            'approvals.list': 'approvals'}.get(action, action)
        if (self._default_projection and self._native_observation_readers_ready
                and projection.runtime is not None and not callable(projection.readers.get(source))
                and source in ('tool_calls', 'tool_calls.get', 'operations.get', 'permissions.get',
                               'logs.read', 'artifacts')):
            # 冷盘初次没有运行库，原生端口仍可在同一 owner 首次写入后装配。热端口继续使用原绑定。
            try:
                runtime_exists = projection.runtime.db_path.is_file()
            except OSError:
                runtime_exists = False
            if runtime_exists:
                self.refresh_observation_readers()
        if callable(projection.readers.get(action)):
            return True
        if action in {'tasks.list', 'tasks.get', 'messages.list'}:
            return projection.store is not None
        if action in {'executions.list', 'executions.get', 'subagents.list', 'subagents.get'}:
            return projection.runtime is not None
        if action in {'events.list', 'agent_tree.get'}:
            return projection.store is not None or projection.runtime is not None
        if action == 'usage.get':
            if (self._default_projection and self._native_observation_readers_ready
                    and not callable(projection.readers.get('usage'))):
                self._refresh_native_usage_readers(projection)
            return any(callable(projection.readers.get(name)) for name in ('usage', 'resource_usage'))
        return callable(projection.readers.get(source))

    # LLM: 关闭功能先拒绝；成本除了公共usage还必须具备内部单窗分组来源，不能虚报能力。
    # 函数用途: 在不读取观察正文的前提下核实准确业务动作接线。
    def ready(self, action):
        spec = resolve_business_action_spec(action)
        if action in {'system.capabilities', 'model_profiles.list'}:
            return True
        if not bool(getattr(self.host.config, 'business_spaces_enabled', False)):
            return False
        self._prepare_live_ports()
        if action not in _BUSINESS_VIEW_ACTIONS:
            self._refresh_native_observation_if_needed()
        if action == 'operations.get':
            return self._observation_ready(action)
        if action in {'costs.dashboard', 'costs.investigations_aggregate'}:
            from ..business_spaces.v13_w12_metrics import costs_ready
            return costs_ready(self)
        implementer = spec.metadata['implementer']
        if implementer.startswith('V13-'):
            from .business_api_v13 import v13_ready
            return v13_ready(action, self)
        if spec.action.startswith('subscriptions.'):
            service = self.subscriptions
            return service is not None and (action == 'subscriptions.list' or callable(service.source_resolver))
        if implementer == 'W1':
            if action == 'approvals.decide':
                return callable(self.approvals) and self._observation_ready('approvals.get')
            return self.spaces.action_ready(action)
        if implementer == 'W3':
            if spec.metadata['effect'] == 'execute':
                ports_ready = callable(self.workflows.context_provider) and callable(self.workflows.engine_factory)
                source = getattr(self, 'workflow_port_source', None) or workflow_port_source(self.host)
                if source[0] == 'explicit':
                    return ports_ready
                return self.complete_host_wired or ports_ready
            return self.workflows is not None
        if implementer == 'W2':
            if action in _COMPLETE_HOST_ACTIONS and not self.complete_host_wired:
                return False
            return callable(getattr(self.background, 'execute', None))
        if implementer == 'W6':
            return action == 'spaces.packages.catalog' or callable(getattr(self.capabilities, 'execute', None))
        return self._observation_ready(action)

    def actor(self, context):
        authorizer = context.content_authorizer or getattr(context.actor, 'content_authorizer', getattr(self.host, 'business_content_authorizer', None))

        # LLM: 将 HostAPIError 异常映射为授权失败 False，满足 BusinessActor 的布尔契约。
        # 函数用途: 供领域权限检查判断当前动作是否被授权。
        def _actor_authorize(action, facts):
            try:
                return context.check(action, facts) is True
            except HostAPIError as exc:
                if exc.code == 'HOST_NOT_READY':
                    raise
                return False

        native = context.authorize
        workflow_authority = (
            ('native_owner_workflow.v1', self.owner_id, context.subject_id, native.channel)
            if context in _ISSUED and isinstance(native, _NativeOwnerAuthorization) and native.channel else None
        )
        return BusinessActor(self.owner_id, context.subject_id, self.spaces,
            _actor_authorize, content_authorizer=authorizer, native_workflow_authority=workflow_authority)

    def _workflow_with_host_call(self, service, context, action, *, host=None):
        from copy import copy

        from ..conversation.host_actor import HostChannelActor

        bind = getattr(getattr(service, 'agent_steps', None), 'bind_host_call', None)
        if not callable(bind):
            return service
        background = _BusinessBackgroundService(self, context, host=host)

        def workflow_actor(record):
            context.check(action, {'owner_id': record.owner_id, 'workflow_ref': record.workflow_id,
                'workflow_run_id': record.workflow_run_id})
            current = context.actor_factory(action) if callable(context.actor_factory) else context.actor
            if not isinstance(current, HostChannelActor):
                raise BusinessError('ACTOR_REQUIRED')
            background._actor(current)
            return current

        local = copy(service)
        local.agent_steps = bind(background_service=background, actor_provider=workflow_actor)
        return local

    # LLM: 每次新建绑定确切观察服务的actor；每一帧/查询仍复核原live上下文。
    # 函数用途: 区分空间操作身份和只读观察身份。
    def observation_actor(self, context: BusinessCallContext) -> BusinessActor:
        if (type(context) is not BusinessCallContext or context not in _ISSUED
                or context.owner_id != self.owner_id
                or Path(context.host.home_paths.owner_home_dir).resolve() != self.owner_home):
            raise BusinessError('ACTOR_REQUIRED')
        return BusinessActor(self.owner_id, context.subject_id, self.observation,
            lambda action, facts: _record_visible(context, action, facts))

    def supported(self, context):
        result = []
        for action in business_action_specs():
            if self.ready(action):
                try:
                    context.check(action, {'owner_id': self.owner_id})
                except HostAPIError:
                    continue
                result.append(action)
        return result

    # LLM: 仅插件取消创建调用局部副本；原生适配器、执行宿主及全部其它依赖保持原对象。
    # 函数用途: 为工作流原任务清理绑定当前实时任务授权，禁止共享handler串用身份。
    def _workflow_cancel_service(self, context):
        from copy import copy

        from ..conversation.session_messaging import cancel_owned_session_task
        from ..workflows.agent_steps import WorkflowAgentSteps
        from ..workflows.business_scope import WorkflowScopeService

        service = self.workflows
        if not isinstance(service, WorkflowScopeService):
            raise HostAPIError('HOST_NOT_READY', 503)
        if service.agent_steps is None:
            return service  # 纯脚本取消不需要Agent执行宿主。
        if not isinstance(service.agent_steps, WorkflowAgentSteps):
            raise HostAPIError('HOST_NOT_READY', 503)
        original = service.agent_steps.background_service

        def cancel_handler(task_id, *, actor, idempotency_key):
            # 只在已知原任务确实需要清理时核宿主；未知派发和已证不存在沿原对账收口。
            if not isinstance(original, BackgroundAgentService):
                raise HostAPIError('HOST_NOT_READY', 503)
            host = original.host
            paths = getattr(host, 'home_paths', None)
            if (getattr(paths, 'owner_id', None) != self.owner_id
                    or context.owner_id != self.owner_id
                    or service.owner_id != self.owner_id
                    or Path(paths.owner_home_dir).resolve() != self.owner_home
                    or Path(context.host.home_paths.owner_home_dir).resolve() != self.owner_home
                    or Path(service.store.owner_home).resolve() != self.owner_home
                    or original.store is not getattr(host, 'conversation_store', None)):
                raise HostAPIError('HOST_NOT_READY', 503)
            task, _ = original._owned_task(task_id, actor)
            return cancel_owned_session_task(host, task, include_descendants=True,
                authorize_task=lambda canonical_task: context.check('tasks.cancel',
                    {'owner_id': context.owner_id, 'task_id': canonical_task.task_id,
                     **{key: (canonical_task.metadata.get('business_context') or {}).get(key)
                        for key in ('space_id', 'project_ref')}}))

        local = copy(service)
        local.agent_steps = copy(service.agent_steps)
        local.agent_steps.cancel_handler = cancel_handler
        return local

    # LLM: 扩展和冻结动作共用实时context，扩展才消费额外请求编号。
    # 函数用途: 在同一个请求局部数据作用域内按唯一Spec分派原生领域与扩展handler。
    @observation_request()
    def invoke(self, action, params, context, *, expected_revision=None, idempotency_key='', request_id=''):
        if action in {'workflows.run', 'workflow_runs.resume'} and callable(context.host_provider):
            # 执行才租用准确 owner 的宿主；租用覆盖引擎运行，读口不构造执行实例。
            facts = {'owner_id': self.owner_id, **params}
            context.check(action, facts)
            with ExitStack() as stack:
                host = _BackgroundPort(self)._complete_host(context, stack)
                context.check(action, facts)
                if host is not None:
                    # 完整宿主也沿原显式接线及缓存入口，不能丢掉已启用的后台执行端口。
                    local = _local_business_services(host)
                    local_context = replace(context, host_provider=None)
                    _ISSUED.add(local_context)
                    return local.invoke(action, params, local_context,
                        expected_revision=expected_revision, idempotency_key=idempotency_key,
                        request_id=request_id)
        spec = resolve_business_action_spec(action)
        if spec.metadata['implementer'].startswith('V13-'):
            from .business_api_v13 import v13_invoke
            return v13_invoke(action, params, context, self, request_id=request_id,
                idempotency_key=idempotency_key, expected_revision=expected_revision)
        actor = self.actor(context)
        if spec.action.startswith('subscriptions.'):
            service = self.subscriptions
            if service is None:
                raise BusinessError('HOST_NOT_READY', details={
                    'dependency': 'owner_subscription_service',
                    'next_action': '绑定同一owner的原订阅服务后重试；未执行订阅操作。',
                })
            # 只更换同owner同根catalog对象绑定；当前subject及逐调用授权函数原样保留。
            result = service.execute(action, params, actor=replace(actor, service=service.catalog),
                expected_revision=expected_revision, idempotency_key=idempotency_key)
            if action in {'subscriptions.pause', 'subscriptions.remove'}:
                # 原控制已提交后只核这份订阅的精确目标；不在读取入口修状态或扫描其它Owner。
                from ..conversation.background_team_lifecycle import (
                    bound_subscription_controller,
                    reconcile_background_identity,
                )
                try:
                    snapshot = service.catalog._read()
                    row = snapshot.get('subscriptions', {}).get(result['subscription']['subscription_id'], {})
                    target = bound_subscription_controller(snapshot, row, actor.owner_id)
                    if target:
                        target_thread = self.host.conversation_store.threads.require(target)
                        if target_thread.owner_id != actor.owner_id:
                            raise BusinessError('BUSINESS_ACCESS_DENIED', effect_outcome='committed', details={
                                'reason': 'subscription_target_owner_mismatch',
                                'next_action': '订阅控制已提交；原目标Owner冲突，保留退休责任并由原Owner核实绑定，不更改目标身份。',
                            })
                        reconcile_background_identity(self.host, target)
                except BusinessError:
                    raise
                except (OSError, ValueError, TypeError, KeyError) as error:
                    raise BusinessError('STORE_UNAVAILABLE', effect_outcome='committed', details={
                        'phase': 'subscription_target_retirement_reconcile', 'exception_type': type(error).__name__,
                        'next_action': '订阅暂停或移除已提交；不要新建订阅。沿原幂等键重试本控制以重核原目标退休义务。',
                    }) from error
            return result
        kwargs = {'expected_revision': expected_revision, 'idempotency_key': idempotency_key}
        if action == 'approvals.decide' and callable(self.approvals):
            return self.approvals(params, context, **kwargs)
        if action == 'system.capabilities':
            return {'schema_version': business_schema_bundle()['schema_version'], 'supported_actions': self.supported(context),
                'transport_modes': ['native_json', 'plugin_v2_call'],
                'limits': {'page_default': 50, 'page_max': 100, 'id_max_utf8_bytes': 128,
                    'cursor_max_chars': 2048, 'log_page_max_bytes': 262144, 'upload_max_bytes': 16777216,
                    'stream_buffer_max_events': 8}}
        if action == 'model_profiles.list':
            from ..plugin_host.model_settings_v2_handlers import ModelSettingsV2Handlers
            return ModelSettingsV2Handlers(self.host.home_paths).business_profiles(params)
        implementer = spec.metadata['implementer']
        if implementer == 'W1':
            return self.spaces.call(action, params, actor=actor, **kwargs)
        if implementer == 'W3':
            from ..plugin_host.contracts import AuthorizedCall
            from ..workflows.business_scope import WorkflowPolicyRefusal

            service = (self._workflow_cancel_service(context)
                if action == 'workflow_runs.cancel' and isinstance(context.actor, AuthorizedCall) else self.workflows)
            bind = getattr(getattr(service, 'agent_steps', None), 'bind_host_call', None)
            if (action in ('workflows.run', 'workflow_runs.resume', 'workflow_runs.cancel')
                    and callable(bind) and not isinstance(context.actor, AuthorizedCall)):
                service = self._workflow_with_host_call(service, context, action)
            normalized_params = params
            if isinstance(params, dict):
                normalized_params = dict(params)
                if 'workflow_ref' in normalized_params and isinstance(normalized_params['workflow_ref'], str) and normalized_params['workflow_ref'].startswith('workflow:'):
                    normalized_params['workflow_ref'] = normalized_params['workflow_ref'][9:]
                if 'workflow_id' in normalized_params and isinstance(normalized_params['workflow_id'], str) and normalized_params['workflow_id'].startswith('workflow:'):
                    normalized_params['workflow_id'] = normalized_params['workflow_id'][9:]
            with ExitStack() as stack:
                if (action == 'workflow_runs.cancel' and callable(bind)
                        and not isinstance(context.actor, AuthorizedCall)):
                    # 原生读取组合没有停止接口；沿原W2控制入口租用准确owner完整实例。
                    # 租用覆盖整个取消及对账，取得后重核同一live授权，不改共享默认端口。
                    host = _BackgroundPort(self)._complete_host(context, stack)
                    context.check(action, {'owner_id': self.owner_id, **normalized_params})
                    service = self._workflow_with_host_call(service, context, action, host=host)
                native = context.authorize
                if (action in ('workflows.run', 'workflow_runs.resume')
                        and context in _ISSUED and isinstance(native, _NativeOwnerAuthorization)
                        and callable(native.queue_attestor)):
                    kwargs['queue_attestor'] = native.queue_attestor
                try:
                    return service.execute(action, normalized_params, actor=actor, **kwargs)
                except WorkflowPolicyRefusal as error:
                    # 领域在副作用前作出的策略拒绝：结构化 not_started，而不是 OUTCOME_UNKNOWN。
                    raise BusinessError(error.error_code, details=error.details) from None
        if implementer == 'W2':
            background_context = context if isinstance(self.background, _BackgroundPort) else context.business_context
            return self.background.execute(action, params, actor=context.actor, context=background_context, **kwargs)
        if implementer == 'W6':
            from ..capability.business_capabilities import BusinessCapabilityService

            backend = self.capabilities
            if backend is None:
                backend = BusinessCapabilityService(self.host)
            business_context = context.business_context
            if business_context is None and isinstance(params, dict) and params.get('space_id'):
                from ..conversation.business_contracts import BusinessExecutionContext
                business_context = BusinessExecutionContext(
                    self.owner_id,
                    params['space_id'],
                    params.get('project_ref'),
                    params.get('task_id') or 'task-standalone',
                    1,
                    None,
                    (),
                    (),
                    'business-context.v1'
                )
            if isinstance(backend, BusinessCapabilityService):
                return backend.execute(action, params, context=business_context, spaces=self.spaces, actor=actor)
            return backend.execute(action, params, context=business_context)
        if action == 'messages.list':
            from .business_api_v13 import v13_conversation_messages
            conversation = v13_conversation_messages(params, context, self)
            if conversation is not None:
                return conversation
        return self.projection.query(action, params, actor=self.observation_actor(context))


def _response(request_id, *, data=None, error=None, accepted=False, effect='none', allowed_actions=()):
    return {'request_id': request_id, 'operation_id': data.get('operation_id') if data else None,
        'state': 'failed' if error else ('accepted' if accepted else 'completed'),
        'data': data or {}, 'error': error, 'allowed_actions': list(allowed_actions), 'warnings': [], 'effect_outcome': effect}


# LLM: 只读取结构化错误；派发原对象保留私有身份，公开响应不新增字段或虚报未执行。
# 函数用途: 将原领域错误映射为冻结业务错误码、HTTP状态和副作用结果。
def _error_code(error):
    from .business_api_v13 import v13_error_status
    if isinstance(error, HostAPIError):
        return error.code, v13_error_status(error.code) or error.status, error.outcome
    code = getattr(error, 'error_code', None) or getattr(error, 'code', None)
    if not isinstance(code, str) or not re.fullmatch(r'[A-Z][A-Z0-9_]{0,127}', code):
        code = 'HOST_NOT_READY'
    status = (409 if code in {'REVISION_CONFLICT', 'IDEMPOTENCY_CONFLICT', 'SPACE_NAME_CONFLICT',
                              'ASSET_VERSION_CONFLICT', 'BINDING_CONFLICT', 'SOURCE_INTENT_CONFLICT',
                              'BACKGROUND_AGENT_LIMIT_REACHED',
                              'SPACE_MISMATCH', 'AGENT_NOT_AVAILABLE', 'IDENTITY_TRANSITION_CONFLICT', 'CONTROLLER_IDENTITY_CONFLICT',
                              'MODEL_PROFILE_UNAVAILABLE', 'SUBAGENT_GUIDANCE_TARGET_NOT_RUNNING', 'SESSION_TASK_RATE_LIMIT',
                              'WORKFLOW_ALREADY_EXISTS', 'WORKFLOW_READ_ONLY',
                              'WORKFLOW_REFERENCE_MISMATCH', 'WORKFLOW_RECYCLED', 'WORKFLOW_NOT_ACTIVE',
                              'WORKFLOW_REFERENCED_OR_COVERAGE_UNKNOWN', 'WORKFLOW_UNASSIGNED',
                              'WORKFLOW_RECONCILIATION_REQUIRED', 'WORKFLOW_RESOLUTION_UNAVAILABLE',
                              'WORKFLOW_SPACE_MISMATCH', 'SUBSCRIPTION_REMOVED'} else
              # S2-6c：归档提示同属未找到；只是"可能已归档"，不能断言永久消失，所以不用 410。
              404 if code.endswith('_NOT_FOUND') or code in {'SPACE_SCOPE_MISMATCH', 'RUNTIME_HISTORY_ARCHIVED'} else
              403 if code in {'ACTOR_REQUIRED', 'BUSINESS_ACCESS_DENIED', 'HUMAN_RESPONSE_REQUIRED',
                             'SOURCE_SCOPE_MISMATCH', 'POLICY_AUTHORIZATION_REQUIRED'} else
              410 if code == 'CURSOR_EXPIRED' else
              400 if code == 'INVALID_SCHEMA' else 503)
    status = v13_error_status(code) or status
    effect = error.effect_outcome if isinstance(error, BusinessError) else 'not_started'
    if isinstance(error, SessionTaskDispatchError):
        effect = error.effect_outcome if error.effect_outcome in {'not_started', 'unknown'} else 'unknown'
    return code, status, effect


# LLM: 只投影原错误显式结构化标量，沿冻结key/value数组与脱敏；不解析异常文案。
# 函数用途: 保留覆盖范围等安全错误细节而不扩张冻结信封。
def _error_details(error):
    from ..common.log_redaction import redact_sensitive_value
    from ..plugin_host.business_action_specs import business_defs
    details = getattr(error, 'details', None)
    if getattr(error, 'code', None) == 'CURSOR_EXPIRED':
        # 游标失效要求重建当前授权快照；不能把旧游标当临时服务故障盲目重试。
        details = {**(details if isinstance(details, dict) else {}),
            'reason': (details or {}).get('reason', 'source_changed_or_cursor_invalid') if isinstance(details, dict) else 'source_changed_or_cursor_invalid',
            'reset_required': True, 'next_action': 'discard_cursor_and_request_fresh_snapshot',
            'retry_same_cursor': False}
    if not details:
        return []
    if isinstance(details, dict):
        # 宿主索引的签名视图还含 owner、路径与签名；公开错误只保留解释覆盖不足所需的四个标量。
        coverage = details.get('source_coverage')
        if type(coverage) is dict:
            details = {**details, **{f'source_coverage.{key}': coverage[key]
                for key in ('status', 'reason', 'through', 'source_size') if key in coverage}}
        details = [{'key': key, 'value': value} for key, value in details.items()
            if isinstance(key, str) and (value is None or type(value) in (str, int, float, bool))]
    try:
        schema = standalone_schema({'type': 'object', 'properties': {
            'details': business_defs()['Error']['properties']['details']}, 'required': ['details'],
            'additionalProperties': False})
        return validate_object({'details': redact_sensitive_value(details)}, schema)['details']
    except (HostAPIError, ValueError, TypeError):
        return []


def _public_host_error_message(error):
    from ..conversation.channels import redact_host_absolute_paths

    return redact_host_absolute_paths(redact_diagnostic_text(error.message))


# LLM: 服务可按宿主寿命复用，调用身份仍须本次发行且匹配真实owner与canonical home。
# 函数用途: 经冻结schema、当前授权和领域端口执行一次业务调用。
def _business_request_facts(context, services, params):
    if type(context) is not BusinessCallContext or context not in _ISSUED:
        raise HostAPIError('CAPABILITY_DENIED', 403)
    if (context.owner_id != services.owner_id
            or Path(context.host.home_paths.owner_home_dir).resolve() != services.owner_home):
        raise HostAPIError('RESOURCE_NOT_FOUND', 404)
    return {'owner_id': services.owner_id, **params}


def execute_business(request, context, services):
    """先校验原ActionSpec，再实时复验身份；不在运输层替领域补结果或重放副作用。"""
    request_id = 'invalid-request'
    entered = False
    completed_effect = None
    spec = None
    details = []
    message = ''
    stage = 'validate_request'
    try:
        if type(request) is not dict or type(request.get('action')) is not str:
            raise HostAPIError('INVALID_SCHEMA')
        spec = resolve_business_action_spec(request['action'])
        submit_alias = False
        if (request['action'] in {'messages.list', 'events.list', 'tasks.submit'}
                and type(request.get('params')) is dict and 'thread_id' in request['params']):
            if type(context) is not BusinessCallContext or context not in _ISSUED:
                raise HostAPIError('CAPABILITY_DENIED', 403)
            from .business_api_v13 import v13_frozen_alias
            request, submit_alias = v13_frozen_alias(request, context, services)
        if not submit_alias:
            request = validate_object(request, spec.native_request_schema)
        request_id = request['request_id']
        facts = _business_request_facts(context, services, request['params'])
        stage = 'check_access'
        context.check(spec.action, facts)
        stage = 'check_readiness'
        if not services.ready(spec.action):
            raise HostAPIError('HOST_NOT_READY', 503, message=(
                f'{spec.action} 的宿主能力当前不可用，本次未执行。请用 system.capabilities 核对该动作是否已启用并可用。'))
        entered = True
        stage = 'invoke'
        if submit_alias:
            from .business_api_v13 import v13_submit_alias
            raw = v13_submit_alias(request, context, services)
        else:
            options = {'request_id': request_id} if spec.metadata['implementer'].startswith('V13-') else {}
            raw = services.invoke(spec.action, request['params'], context,
                expected_revision=request.get('expected_revision'), idempotency_key=request.get('idempotency_key', ''),
                **options)
        # 原端口显式返回DomainResult(202,...)才算耐久受理；不凭state字段猜运输状态。
        from ..plugin_host.contracts import DomainResult
        accepted = isinstance(raw, DomainResult) and raw.http_status == 202
        completed_effect = 'none' if spec.metadata['effect'] == 'read' else ('running' if accepted else 'committed')
        stage = 'validate_result'
        data = spec.validate_result(thaw(raw.data) if isinstance(raw, DomainResult) else raw, accepted=accepted)
        stage = 'recheck_access'
        context.check(spec.action, facts)
        # 领域显式给出的 allowed_actions 才是可调用动作；没有该字段的动作保持空，不从目录推断。
        allowed = data.get('allowed_actions') if isinstance(data, dict) else None
        return (202 if accepted else 200), _response(request_id, data=data, accepted=accepted,
            effect=completed_effect, allowed_actions=allowed if isinstance(allowed, list) else ())
    except (HostAPIError, BusinessError, SessionTaskDispatchError) as error:
        code, status, effect = _error_code(error)
        details = _error_details(error)
        if isinstance(error, HostAPIError):
            message = _public_host_error_message(error)
    except (OSError, ValueError, TypeError, RuntimeError, KeyError) as error:
        if isinstance(error, ToolCancelled) and spec is not None and spec.metadata["effect"] == "read":
            from .http_service import http_read_cancellation_requested

            if http_read_cancellation_requested():
                raise
        # 未声明可公开的异常可能带参数原文。发布已知动作、失败阶段、异常类型和系统原因，
        # 领域端口返回以后出错时保留它已经产生的效果，不能把一次提交解释成可重试的写失败。
        mutating = entered and spec is not None and spec.metadata['effect'] != 'read'
        code, status, effect = ('OUTCOME_UNKNOWN', 503, 'unknown') if mutating else ('HOST_NOT_READY', 503, 'not_started')
        action = spec.action if spec is not None else 'business'
        message = f'{action} 在 {stage} 阶段发生 {type(error).__name__}'
        details = [{'key': 'stage', 'value': stage}, {'key': 'exception_type', 'value': type(error).__name__}]
        if isinstance(error, OSError) and type(error.errno) is int and 0 < error.errno < 4096:
            details.append({'key': 'errno', 'value': error.errno})
            message += f'（errno {error.errno}，{os.strerror(error.errno)}）'
        if mutating:
            hint = '用原 request_id 和幂等键核对原对象或操作记录，再决定下一步。请勿重新发起写操作。'
        else:
            hint = '按原 request_id 查看 Gateway 诊断，核实该动作依赖的数据源或服务后再重新查询。'
        details.append({'key': 'next_action', 'value': hint})
        message += '。' + hint
        effect = completed_effect or effect
    if completed_effect is not None and effect == 'not_started':
        # 末核撤权只隐藏返回数据，不把原端口已经完成的提交谎报成未执行。
        effect = completed_effect
    if stage == 'validate_result' and completed_effect is not None:
        # validate_object 同时校验输入和返回值，其原始提示按输入失败措辞，不能让模型再次提交。
        message = f'{spec.action} 的原执行已返回，结果未通过宿主响应校验。请按原 request_id 核对结果。'
        details = [item for item in details if item['key'] != 'next_action']
        details.append({'key': 'next_action', 'value': '核对原执行结果及字段约束，勿重新发起写操作。'})
    if status == 503 and effect in {'unknown', 'committed', 'running'}:
        # 历史业务协议的 retryable 表示 503 可以恢复，不给当前写请求重放权。
        details = [item for item in details if item['key'] != 'retry_same_request']
        if len(details) > 62:
            details = details[:61] + [{'key': 'details_truncated', 'value': True}]
        details.append({'key': 'retry_same_request', 'value': False})
        if not any(item['key'] == 'next_action' for item in details):
            details.append({'key': 'next_action', 'value': '用原 request_id、幂等键和目标记录核对已发生的操作，勿重发原写请求。'})
    error = {'code': code, 'message': message or code, 'retryable': status == 503, 'details': details}
    return status, _response(request_id, error=error, effect=effect)


def dispatch_business_action(request: dict, *, authenticated_context: object, services: object) -> dict:
    """冻结公共函数；HTTP状态只在运输包装消费，业务回执保持同一封闭投影。"""
    return execute_business(request, authenticated_context, services)[1]


def _native_business_owner(handler, base, scope):
    from .control_service import resolve_gateway_scope_owner
    from .managed_workspace_submit import managed_portal_owner, require_managed_portal_principal

    root = base.home_paths.root
    hinted = managed_portal_owner(root, scope.user_id, scope.channel)
    middleware = getattr(handler, '_auth_middleware', None)
    headers = getattr(handler, 'headers', None)
    if (hinted is not None and middleware is not None and headers is not None
            and middleware.credential_kind(headers) in {'local', 'deployment'}):
        require_managed_portal_principal(handler, hinted, root, scope.user_id, scope.channel)
        return hinted, replace(scope, resolved_owner=hinted, all_user_access=False), hinted
    return resolve_gateway_scope_owner(base, scope), scope, hinted


def _native_owner_state(root, owner):
    if owner.owner_kind == 'user':
        from ..plugin_host.owner_context import owner_state
        from ..user_space.local_user_store import LocalUserStore

        owner_state(LocalUserStore(root), owner)


def _native_background_actor(host, scope, action):
    from uuid import uuid4

    from ..conversation.host_actor import HostChannelActor

    store = getattr(host, 'conversation_store', None)
    if store is None:
        raise HostAPIError('HOST_NOT_READY', 503)
    home = host.home_paths
    binding = {'channel': scope.channel, 'channel_conversation_id': scope.conversation_id,
               'channel_user_id': scope.user_id}
    source, error = store.threads.resolve_report(**binding)
    if error:
        raise HostAPIError('HOST_NOT_READY', 503)
    if source is None:
        if resolve_business_action_spec(action).metadata['effect'] == 'read':
            raise BusinessError('ACTOR_REQUIRED', details={
                'reason': 'conversation_thread_not_bound',
                'side_effect_state': 'not_started',
                'next_action': '当前通道会话尚未绑定对话线程，本次未读取也未创建任何内容；'
                               '请在已绑定的 TUI 或 Web 会话内用 /team list 查看后台代理。',
            })
        source = store.threads.get_or_create({**binding, 'canonical_user_id': scope.user_id,
            'owner_id': home.owner_id, 'owner_home': str(home.owner_home_dir)}, metadata_workspace_unbound=action == 'sessions.space.set')
    if source.owner_id != home.owner_id or source.owner_home != str(home.owner_home_dir):
        raise BusinessError('RESOURCE_NOT_FOUND')
    return HostChannelActor(home.owner_id, source.thread_id, 'business-' + uuid4().hex,
        scope.channel, scope.conversation_id, scope.user_id)


def _workflow_queue_seal(root, credential, source, record, definition, queue, *, create=False):
    from ..user_space.interaction_refs import interaction_key
    from ..user_space.owner_resolver import resolve_owner_home
    from ..workflows.engine import queued_workflow_binding
    from ..workflows.models import redact_bearer_values

    key = interaction_key(resolve_owner_home(root).home_dir, create=create)
    # 与规范运行存储共用脱敏投影，认证材料只作为当前宿主密钥的派生输入。
    immutable = {
        'issuer': queue['authority'], 'nonce': queue['nonce'], 'owner_local': queue['owner_local'],
        'submitter': queue['submitter'],
        'source': source, 'run': queued_workflow_binding(record),
        'definition': {k: v for k, v in definition.items() if k != '_initial_queue'},
    }
    if create:
        immutable = redact_bearer_values(immutable)
    payload = json.dumps(immutable, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    issuer = hmac.digest(key, b'native-workflow-credential.v1\0' + credential.encode(), 'sha256')
    return hmac.digest(issuer, b'native-workflow-queue.v1\0' + payload, 'sha256').hex()


def _native_workflow_attestor(handler, root, owner, scope):
    from ..auth.middleware import _handler_peer_ip, _header_count, _header_value

    middleware = getattr(handler, '_auth_middleware', None)
    headers = getattr(handler, 'headers', None)
    if middleware is None or headers is None:
        return None
    kind = middleware.credential_kind(headers)
    if kind not in ('local', 'deployment'):
        return None

    def attest(record, definition, queue, *, create=True):
        if (middleware.credential_kind(headers) != kind or not middleware.check_trusted(headers, _handler_peer_ip(handler))
                or middleware.extract_identity(headers, _handler_peer_ip(handler)) != (scope.user_id, scope.channel)):
            raise BusinessError('CAPABILITY_DENIED', details={
                'reason': 'original_gateway_credential_changed', 'effect_outcome': 'not_started',
                'next_action': '原工作流尚未受理，请用本人当前宿主凭据核实身份后重新请求。'})
        credential = _header_value(headers, middleware.HEADER_TOKEN)
        source = {'owner': asdict(owner), 'conversation_id': scope.conversation_id, 'kind': kind,
            'managed': scope.resolved_owner is not None,
            'role': middleware.get_permission(headers, _handler_peer_ip(handler)).role.value,
            'user_header': _header_count(headers, middleware.HEADER_USER_ID) == 1
                           and bool(_header_value(headers, middleware.HEADER_USER_ID)),
            'channel_header': _header_count(headers, middleware.HEADER_CHANNEL) == 1
                              and bool(_header_value(headers, middleware.HEADER_CHANNEL))}
        return {'source': source, 'seal': _workflow_queue_seal(root, credential, source, record, definition, queue, create=create)}

    return attest


@contextmanager
def recover_native_workflow_engine(home, record, definition, *, config=None):
    """仅取当前运行网关的原生签发者，租用原 owner 执行端口一回。"""
    from types import SimpleNamespace

    from ..user_space.managed_owner_generation import (
        bind_managed_owner_generation,
        require_managed_owner_generation,
    )
    from ..user_space.owner_resolver import resolve_owner_home
    from ..workflows.engine import QueuedWorkflowDeferred
    from ..workflows.subworkflow_steps import _ACTIVE_SUBWORKFLOW_RUN_CHAIN
    from . import http_service
    from .http_handlers import _gateway_control_scope
    from .request_worker import OwnerScopeUnavailableError

    server = http_service._server_instance
    base = getattr(server, 'agent', None)

    def listening():
        return (server is not None and base is not None and http_service._server_instance is server
                and server.server is not None and not server._stop_event.is_set()
                and (config is None or base.config is config) and base.home_paths.root == home.root)

    if not listening():
        raise QueuedWorkflowDeferred('original_gateway_host_unavailable')
    queue = definition['_initial_queue']
    proof, authority = queue['host_proof'], queue.get('authority')
    if (not isinstance(proof, dict) or not isinstance(proof.get('source'), dict) or type(proof.get('seal')) is not str
            or not isinstance(authority, list) or len(authority) != 4 or authority[0] != 'native_owner_workflow.v1'
            or any(type(value) is not str or not value for value in authority)
            or authority[1] != record.owner_id or record.owner_id != home.owner_id):
        raise QueuedWorkflowDeferred('original_host_proof_invalid')
    source = proof['source']
    _, _, subject, channel = authority
    middleware = server.auth_middleware
    kind = source.get('kind')
    if middleware is None or kind not in ('local', 'deployment'):
        raise QueuedWorkflowDeferred('original_gateway_credential_unavailable')
    credential = middleware._local_client_credential if kind == 'local' else middleware.auth_token
    if not credential:
        raise QueuedWorkflowDeferred('original_gateway_credential_unavailable')
    try:
        seal = _workflow_queue_seal(home.root, credential, source, record, definition, queue)
    except (OSError, ValueError):
        raise QueuedWorkflowDeferred('original_host_proof_unavailable') from None
    if not hmac.compare_digest(proof['seal'].encode(), seal.encode()):
        raise QueuedWorkflowDeferred('original_host_proof_or_credential_changed')
    headers = {middleware.HEADER_TOKEN: credential}
    if source['user_header']:
        headers[middleware.HEADER_USER_ID] = subject
    if source['channel_header']:
        headers[middleware.HEADER_CHANNEL] = channel
    transport = SimpleNamespace(_auth_middleware=middleware, headers=headers)
    original_scope = _gateway_control_scope(transport, {'conversation_id': source['conversation_id']},
                                           user_id=subject, channel=channel)

    def check_identity():
        if not getattr(base.config, 'business_spaces_enabled', False):
            raise QueuedWorkflowDeferred('current_workflow_host_disabled')
        if (not listening() or server.auth_middleware is not middleware
                or middleware.credential_kind(headers) != kind or not middleware.check_trusted(headers)
                or middleware.extract_identity(headers) != (subject, channel)
                or middleware.get_permission(headers).role.value != source['role']):
            raise QueuedWorkflowDeferred('original_gateway_principal_no_longer_verified')
        try:
            owner, scope, _ = _native_business_owner(transport, base, original_scope)
        except OwnerScopeUnavailableError:
            raise QueuedWorkflowDeferred('original_gateway_owner_no_longer_verified') from None
        if (asdict(owner) != source['owner'] or (scope.resolved_owner is not None) != source['managed']
                or resolve_owner_home(home.root, owner).home_dir != home.owner_home_dir):
            raise QueuedWorkflowDeferred('original_gateway_owner_no_longer_verified')
        _native_owner_state(home.root, owner)
        return owner, scope

    owner, scope = check_identity()
    with ExitStack() as stack:
        host = owner_complete_host(server, owner, stack)
        if host.home_paths.owner_id != home.owner_id or host.home_paths.owner_home_dir != home.owner_home_dir:
            raise QueuedWorkflowDeferred('original_owner_host_mismatch')
        generation = getattr(host, '_managed_owner_generation', None)
        if source['managed'] and generation is None:
            raise QueuedWorkflowDeferred('original_managed_owner_generation_unavailable')
        stack.enter_context(bind_managed_owner_generation(generation))
        require_managed_owner_generation('workflow_queue_recovery')
        if not getattr(host.config, 'business_spaces_enabled', False):
            raise QueuedWorkflowDeferred('current_workflow_host_disabled')
        services = _local_business_services(host)
        if (not callable(services.workflows.engine_factory) or not callable(services.workflows.context_provider)
                or not services.ready('workflows.run')):
            raise QueuedWorkflowDeferred('current_workflow_ports_unavailable')

        def authorize(action, facts):
            check_identity()
            require_managed_owner_generation('workflow_queue_effect')
            return (action in {'workflows.run', 'spaces.list', 'spaces.get', 'tasks.assign', 'interfaces.resolve', 'assets.get'}
                    and facts.get('space_id', record.business_context.get('space_id')) == record.business_context.get('space_id')
                    and facts.get('binding_id', record.business_context.get('binding_id')) == record.business_context.get('binding_id')
                    and facts.get('project_ref', record.business_context.get('project_ref')) == record.business_context.get('project_ref'))

        context = bind_business_context(host, authorize=authorize, subject_id=subject,
            actor_factory=lambda action: _native_background_actor(host, scope, action))
        service = services._workflow_with_host_call(services.workflows, context, 'workflows.run', host=host)
        engine = service._engine(services.actor(context))
        live_authorizer = engine.run_authorizer

        def authorize_run(current, phase):
            chain = _ACTIVE_SUBWORKFLOW_RUN_CHAIN.get()
            original = (current.workflow_run_id == record.workflow_run_id and current.workflow_id == record.workflow_id)
            descendant = (current.trigger_kind == 'subworkflow' and chain and chain[0] == record.workflow_run_id
                          and current.parent_workflow_run_id == chain[-1])
            if not (original or descendant) or current.owner_id != record.owner_id:
                raise QueuedWorkflowDeferred('original_run_binding_changed')
            return live_authorizer(current, phase)

        engine.run_authorizer = authorize_run
        yield engine


@dataclass(frozen=True)
class _NativeBusinessSources:
    config: object
    complete_host: bool
    ports_wired: bool
    operations: object
    store_root: Path | None
    base_store: object
    workflow_ports: tuple
    base_ports: tuple
    install_reference_reader: bool

    @classmethod
    def from_host(cls, host, workflow_ports, base_ports, *, same_owner, install_reference_reader=False):
        store = getattr(host, 'conversation_store', None)
        return cls(host.config, host.business_complete_host_wired, getattr(host, '_business_host_ports_wired', False),
                   getattr(host, 'business_operation_store', None), getattr(getattr(store, 'storage', None), 'root', None),
                   store if same_owner else None, workflow_ports, tuple(base_ports), install_reference_reader)

    def matches(self, services):
        if services is None:
            return False
        other = services._native_sources
        return (self.config is other.config and self.complete_host == other.complete_host
                and self.ports_wired == other.ports_wired and self.operations is other.operations
                and self.store_root == other.store_root and self.base_store is other.base_store
                and _same_port_source(self.workflow_ports, other.workflow_ports)
                and self.install_reference_reader == other.install_reference_reader
                and getattr(services.host, 'business_reference_reader', None) is services._native_reference_reader
                and len(self.base_ports) == len(other.base_ports)
                and all(old_key == key and old is current
                        for (old_key, old), (key, current) in zip(self.base_ports, other.base_ports)))


def _native_business_services(server, host, sources):
    lock = getattr(server, '_business_services_lock', None)
    if lock is None:
        lock = vars(server).setdefault('_business_services_lock', Lock())
    key = (host.home_paths.owner_id, str(host.home_paths.owner_home_dir))
    with lock:
        cache = getattr(server, '_business_services', None)
        if cache is None:
            cache = server._business_services = {}
        previous = cache.get(key)
        if sources.matches(previous):
            return previous

    services = BusinessServices(host)
    services._native_sources = sources
    services.workflow_port_source = sources.workflow_ports
    if sources.install_reference_reader:
        def _default_ref_reader(kind, ref_id, _actor, _store=host.conversation_store):
            if kind != 'task':
                return None
            stask = _store.session_tasks.load(str(ref_id))
            bc = (getattr(stask, 'metadata', None) or {}).get('business_context') if stask is not None else None
            if isinstance(bc, dict):
                return {'owner_id': bc.get('owner_id'), 'space_id': bc.get('space_id'), 'task_id': stask.task_id}
            return None
        host.business_reference_reader = _default_ref_reader
    services._native_reference_reader = getattr(host, 'business_reference_reader', None)

    with lock:
        selected = cache.get(key)
        if sources.matches(selected):
            return selected
        if selected is not None and selected is not previous:
            # 构造期间已发布另一来源；当前调用保留自己的实例，避免覆盖并发发布。
            return services
        evicted = cache.pop(next(iter(cache))) if selected is None and len(cache) >= 64 else None
        cache[key] = services
    del evicted
    return services


def native_business_context(handler, server):
    """只消费原HTTP身份并只读装配owner Store；线程创建延至已验证的W2写动作，控制宿主只在调用内租用。"""
    from ..auth.middleware import _handler_peer_ip
    from ..observability.concurrency_metrics import owner_model_activity_provider
    from ..user_space.owner_resolver import home_paths_with_owner, resolve_owner_home
    from .control_service import resolve_gateway_scope_owner
    from .http_handlers import (
        _gateway_control_scope,
        _request_channel,
        _request_group_chat_metadata,
    )
    base = server.agent
    if base is None:
        raise HostAPIError('HOST_NOT_READY', 503)
    base_home = base.home_paths
    headers = getattr(handler, 'headers', None)
    if headers is None and getattr(handler, '_auth_middleware', None) is not None:
        raise HostAPIError('CAPABILITY_DENIED', 403)
    user_id, channel = _request_channel(handler)
    # 客户端可用原X-Conversation-Id选择本人已有会话作为W2来源；缺省仍为default，owner/通道/用户由认证头决定。
    conversation = str(headers.get('X-Conversation-Id') or '').strip() if headers is not None else ''
    scope_body: dict = {'conversation_id': conversation} if conversation else {}
    # 群聊调用方与 /ask 同一 owner 裁决：转交认证头里的群聊身份，否则会落到发送者个人 owner。
    if group_chat := _request_group_chat_metadata(handler):
        scope_body['metadata'] = group_chat
    scope = _gateway_control_scope(handler, scope_body, user_id=user_id, channel=channel)
    from .managed_workspace_submit import require_managed_portal_principal

    owner, scope, managed_owner_hint = _native_business_owner(handler, base, scope)
    managed_owner = scope.resolved_owner
    home = home_paths_with_owner(base_home, resolve_owner_home(base_home.root, owner))
    wired = complete_host_wired(server)
    host = SimpleNamespace(home_paths=home, config=base.config, business_complete_host_wired=wired,
        _business_model_activity_provider=(owner_model_activity_provider(home.owner_home_dir, home.owner_id)
            if bool(getattr(base.config, 'business_spaces_enabled', False)) else None))
    # 路径句柄仅供可信只读适配器关联原生push；不接受JSON路径，也不因此授予其它owner权限。
    host.business_v13_gateway_paths = server.paths
    host.business_read_view = _native_business_read_view(server)
    from .business_api_v13_readers import native_approval_readers

    # 素材、用量、执行日志等观察来源有自己的运行库。认证和名册不做与当前动作无关的 SQL 探测。
    host.native_observation_readers_provider = lambda: native_approval_readers(
        base, server.paths, home.owner_id, getattr(host, 'conversation_store', None))
    from .request_event_hub import hub_for_paths
    hub = hub_for_paths(server.paths)
    if hub is not None:
        host.business_event_signal_factory = lambda: hub.signal(("owner", home.owner_id))

    if managed_owner is not None:
        from .managed_owner_runtime import managed_owner_config
        from .owner_conversation_store import owner_conversation_store_from_config

        restricted_config = managed_owner_config(home.root, managed_owner, base.config)
        host.conversation_store = owner_conversation_store_from_config(restricted_config, home, initialize=False)
    elif getattr(base, 'conversation_store', None) is not None:
        from .owner_conversation_store import owner_conversation_store
        host.conversation_store = owner_conversation_store(base, home, initialize=False)
    port_source = ('none',)
    ports = []
    if base_home.owner_id == home.owner_id:
        # 只携带同 owner 的原操作只读端口；不把基座工具注册表或执行权暴露到 HTTP 投影。
        host.business_operation_store = getattr(getattr(base, 'tools', None), 'operation_store', None)
        from ..workflows.native_governance import current_workflow_author
        host.business_review_author_provider = lambda: current_workflow_author(base)
        # 先取装配标记，再投影端口，避免把装配中的旧端口标为就绪。
        for key in ('_business_host_ports_wired', 'business_projection', 'business_reference_reader',
                    'business_active_references', 'business_governance', 'business_background',
                    'business_capabilities', 'business_subscriptions',
                    'business_context_provider', 'workflow_engine_factory', 'workflow_agent_steps', 'subagents',
                    'business_v13_providers', 'business_v13_clock',
                    'business_space_reference_resolver', 'business_workflow_reference_reader',
                    'task_business_context', 'business_content_authorizer'):
            if hasattr(base, key):
                port = getattr(base, key)
                setattr(host, key, port)
                ports.append((key, port))
        # 同一Owner才复用基座已登记的owner绑定工作流引擎；其它Owner缺端口时如实未就绪。
        port_source = workflow_port_source(base)
        engine_factory, context_provider = workflow_run_ports(base, port_source)
        host.workflow_engine_factory, host.business_context_provider = engine_factory, context_provider
    elif getattr(base, '_business_host_ports_wired', False):
        from .business_host_ports import wire_business_host_ports

        wire_business_host_ports(host)

    install_reference_reader = (getattr(host, 'business_reference_reader', None) is None
        and getattr(host, 'conversation_store', None) is not None
        and ('business_reference_reader' not in getattr(base, '__dict__', {})
             or getattr(base, 'business_reference_reader', None) is not None))
    for name in _NativeBusinessRequestPorts.__dataclass_fields__:
        setattr(host, name, _native_request_port_unavailable)
    settings = _NativeBusinessSources.from_host(host, port_source, ports,
        same_owner=base_home.owner_id == home.owner_id, install_reference_reader=install_reference_reader)
    services = _native_business_services(server, host, settings)
    host = services.host

    def check(action, facts):
        middleware = getattr(handler, '_auth_middleware', None)
        if middleware is not None:
            headers = getattr(handler, 'headers', None)
            if (headers is None or not middleware.check_trusted(headers, _handler_peer_ip(handler))
                    or middleware.extract_identity(headers, _handler_peer_ip(handler)) != (user_id, channel)):
                return False
        if resolve_gateway_scope_owner(base, scope) != owner:
            return False
        if action == 'sessions.submit' or (managed_owner_hint is not None and action in {'sessions.list', 'sessions.space.get'}):
            require_managed_portal_principal(handler, owner, base_home.root, user_id, channel)
        _native_owner_state(home.root, owner)
        # 原批准票据必须走专用人类issuer；本通用JSON上下文不能签出批准。
        if resolve_business_action_spec(action).human_authorization_required:
            auth_fn = getattr(host, 'business_content_authorizer', None)
            return callable(auth_fn) and auth_fn(dict(facts)) is True
        return True

    def background_actor(action):
        return _native_background_actor(host, scope, action)

    def business_session_list(*, limit, cursor, include_inflight):
        from .client_session_list import gateway_client_session_list

        return gateway_client_session_list(server, scope, limit=limit, cursor=cursor,
            include_inflight=include_inflight)

    def business_session_space(action, params, *, services, expected_revision=None, idempotency_key=''):
        from .business_api_v13_session_space import session_space_operation

        context = request_context()
        if context is None:
            raise HostAPIError('CAPABILITY_DENIED', 403)
        context.check(action, {'owner_id': home.owner_id, **params})
        store = getattr(host, 'conversation_store', None)
        if store is None:
            raise HostAPIError('HOST_NOT_READY', 503)
        binding = {'channel': channel, 'channel_conversation_id': scope.conversation_id,
                   'channel_user_id': user_id}
        thread, error = store.threads.resolve_report(**binding)
        if error:
            raise HostAPIError('HOST_NOT_READY', 503)
        if action == 'sessions.space.set':
            source = background_actor(action)
            thread = store.threads.require(source.source_thread_id)
        return session_space_operation(home, store.threads, thread, actor_id=user_id,
            action=action, params=params, services=services, context=context,
            expected_revision=expected_revision, idempotency_key=idempotency_key)

    def business_session_submit(params, *, idempotency_key):
        from .managed_workspace_submit import submit_managed_workspace

        context = request_context()
        if context is None:
            raise HostAPIError('CAPABILITY_DENIED', 403)
        context.check('sessions.submit', {'owner_id': home.owner_id, **params})
        return submit_managed_workspace(handler, server, base, home, scope, params,
                                        idempotency_key=idempotency_key)

    # LLM: 原生管理员判定留在请求闭包，不能被业务RBAC角色或缓存替代。
    # 函数用途: 复用原认证中间件当前管理员裁决。
    def native_admin():
        middleware = getattr(handler, '_auth_middleware', None)
        if middleware is None:
            return home.owner_provider == 'local' and home.owner_kind == 'main'
        headers = getattr(handler, 'headers', None)
        return headers is not None and middleware.require_admin(headers, _handler_peer_ip(handler))[0] is True

    # 提供者只绑定本次已解析的owner；调用时由端口先过同一live check再租用，不缓存宿主或授权。
    # 名册每行仍校验当前规范身份/空间；此发行门只按 owner 和认证头裁决，整次调用前后核对。
    attestor = _native_workflow_attestor(handler, home.root, owner, scope)
    request_ports = _NativeBusinessRequestPorts(
        business_session_list, business_session_space, business_session_submit, native_admin)
    request_host = _NativeBusinessRequestHost(host, request_ports)
    context = bind_business_context(request_host, authorize=_NativeOwnerAuthorization(check, channel, attestor, request_ports), subject_id=user_id,
        actor_factory=background_actor, host_provider=lambda stack: owner_complete_host(server, owner, stack))
    request_context = ref(context)
    return context, services


# 原运输门裁决来源，此适配器收集拒绝响应供业务路由生成标准信封。
class _RequireBusinessTransportSourceResponse:
    def __init__(self, handler, denial):
        self._handler = handler
        self._denial = denial

    def __getattr__(self, name):
        return getattr(self._handler, name)

    def _send_json(self, status, body):
        self._denial.update(status=status, body=body)


def _require_business_transport(handler):
    from ..auth.middleware import require_trusted_source
    headers = getattr(handler, 'headers', None)
    if headers is None:
        raise HostAPIError('CAPABILITY_DENIED', 403)
    denial = {}

    if require_trusted_source(_RequireBusinessTransportSourceResponse(handler, denial)):
        body = denial.get('body', {})
        code = body.get('error_code', 'CAPABILITY_DENIED') if isinstance(body, dict) else 'CAPABILITY_DENIED'
        if not isinstance(code, str) or not re.fullmatch(r'[A-Z][A-Z0-9_]{0,127}', code):
            code = 'CAPABILITY_DENIED'
        error = HostAPIError(code, denial.get('status', 403))
        error.details = {
            'reason': 'business_transport_authentication_rejected',
            'next_action': '当前客户端凭据或边缘身份已无效；在原宿主重新连接以刷新凭据，核对登录身份后重新发起。不要修改 owner_id 或借其它客户端绕过。',
            'retry_same_request': False}
        raise error


def reject_untrusted_business_source(handler):
    """前置认证门仍由原middleware裁决，只将拒绝投影为业务冻结信封。"""
    try:
        _require_business_transport(handler)
    except HostAPIError as error:
        code, status, effect = _error_code(error)
        response = _response('invalid-request', error={'code': code, 'message': code,
            'retryable': False, 'details': _error_details(error)}, effect=effect)
        handler._send_json(status, response)
        return True
    return False


def _native_source(handler):
    from urllib.parse import urlsplit

    _require_business_transport(handler)
    headers = handler.headers
    origin = headers.get('Origin')
    if origin is not None:
        parsed = urlsplit(origin)
        if parsed.scheme not in {'http', 'https'} or parsed.netloc != headers.get('Host'):
            raise HostAPIError('CAPABILITY_DENIED', 403)
    return True


def _native_json(handler):
    from ..plugin_host.schemas import REQUEST_MAX_BYTES, strict_json
    headers = getattr(handler, 'headers', None)
    if headers is None:
        raise HostAPIError('INVALID_SCHEMA')
    lengths = headers.get_all('Content-Length', [])
    if (len(lengths) != 1 or not re.fullmatch(r'[0-9]{1,10}', lengths[0])
            or headers.get('Transfer-Encoding') is not None
            or headers.get('Content-Encoding') is not None
            or headers.get_content_type() != 'application/json'):
        raise HostAPIError('INVALID_SCHEMA')
    length = int(lengths[0])
    if length > REQUEST_MAX_BYTES:
        raise HostAPIError('PAYLOAD_TOO_LARGE', 413)
    raw = handler.rfile.read(length)
    if len(raw) != length:
        raise HostAPIError('INVALID_SCHEMA')
    return strict_json(raw)


# 名册类只读方法各自同时执行的上限：60-TUI 实测 background_agents.list 占住 121/128 个 HTTP 工人。
_LIST_METHOD_CONCURRENCY_COUNT = 4
# 同一 owner 在单个名册方法上最多同时占用的席位数：一个 owner 不能独占方法的全部席位（HC-10 修法4：每 owner 至多 1–2 席）。
_LIST_METHOD_OWNER_CONCURRENCY_COUNT = 2
# 名册读取合计永不占用的通用 HTTP 工人数：小工人池下也给暂停/恢复/退役等业务控制动作留出工人。
_LIST_CONTROL_RESERVED_WORKERS_COUNT = 2
# 名册方法满额时 503 响应建议客户端等待的秒数（Retry-After）。
_LIST_METHOD_RETRY_AFTER_SECONDS = 2
_LIST_METHODS = frozenset({'background_agents.list', 'background_agents.get'})


# LLM: 方法总席位、owner 子配额与控制预留在一把锁内一次裁决；任一已满立即拒绝，不排队、不进领域。
#   owner 计数是引用计数，归零即删表项，表项数不超过在途名册请求数（有界，铁律⑤）。
class _ListMethodAdmission:
    def __init__(self, actions):
        self._lock = Lock()
        self.methods = dict.fromkeys(actions, 0)
        self.owners: dict[tuple[str, str], int] = {}

    # 函数用途: 为一次名册请求占一个席位；方法、该 owner 子配额或控制预留任一已满时返回 False。
    def enter(self, action, owner, workers=None):
        return self.admit(action, owner, workers) is None

    def admit(self, action, owner, workers=None):
        """只在拒绝时返回同一锁内的公开配额证据。"""
        key = (action, owner)
        with self._lock:
            held, mine = self.methods[action], self.owners.get(key, 0)
            roster_cap = max(1, workers - _LIST_CONTROL_RESERVED_WORKERS_COUNT) if workers else None
            roster_held = sum(self.methods.values()) if roster_cap is not None else None
            if held >= _LIST_METHOD_CONCURRENCY_COUNT:
                reason = 'method_capacity'
            elif mine >= _LIST_METHOD_OWNER_CONCURRENCY_COUNT:
                reason = 'owner_capacity'
            elif roster_cap is not None and roster_held >= roster_cap:
                reason = 'control_workers_reserved'
            else:
                self.methods[action] = held + 1
                self.owners[key] = mine + 1
                return None
            details = {'reason': reason, 'action': action,
                'method_in_use': held, 'method_limit': _LIST_METHOD_CONCURRENCY_COUNT,
                'owner_in_use': mine, 'owner_limit': _LIST_METHOD_OWNER_CONCURRENCY_COUNT}
            if roster_cap is not None:
                details.update(roster_in_use=roster_held, roster_limit=roster_cap,
                               control_workers_reserved=max(0, workers - roster_cap))
            return details

    # 函数用途: 归还席位；owner 计数归零即删除表项。
    def leave(self, action, owner):
        key = (action, owner)
        with self._lock:
            self.methods[action] -= 1
            left = self.owners[key] - 1
            if left:
                self.owners[key] = left
            else:
                del self.owners[key]


_LIST_ADMISSION = _ListMethodAdmission(_LIST_METHODS)


# LLM: 满额只回固定 503 + Retry-After，不进领域、不读账本；effect 恒为 not_started，客户端可安全重试。
# 函数用途: 名册方法并发满额时立即拒绝本次请求。
# 名册读视图快照的最长复用秒数；线程/任务/认领/引导目录 stamp 变化会更早触发刷新。
_BUSINESS_VIEW_REFRESH_SECONDS = 2.0
_BUSINESS_VIEW_ACTIONS = frozenset({'background_agents.list', 'background_agents.get'})
_BUSINESS_VIEW_INIT = Lock()
_BUSINESS_CURSOR_KEY = secrets.token_bytes(32)


def _projected_background_execution(store, runtime, thread):
    from ..conversation.background_execution_view import thread_execution_view

    try:
        return thread_execution_view(store, runtime, thread)
    except sqlite3.Error:
        raise ValueError('EXECUTION_AUTHORITY_UNAVAILABLE') from None


@dataclass(frozen=True)
class _BusinessRosterSource:
    owner_id: str
    source_thread_id: str


def _roster_space_visible(require_space, space_id, actor):
    try:
        require_space(space_id, actor)
    except BusinessError as error:
        if error.code in {'SPACE_NOT_FOUND', 'RESOURCE_NOT_FOUND'}:
            return False
        raise
    return True


class _BusinessRosterProjection(BackgroundAgentService):
    """复用名册的只读数据源，发布过程不接收可用于披露的请求身份。"""

    def __init__(self, service, actor):
        request_host = service.host
        subagents = getattr(request_host, 'subagents', None)
        super().__init__(SimpleNamespace(home_paths=request_host.home_paths, config=request_host.config,
            conversation_store=service.store, subagents=SimpleNamespace(runtime_db=getattr(subagents, 'runtime_db', None))))
        projection = service.services.projection
        # 继承的执行关联读取沿用观察库；调度状态仍用同一原 subagent 数据端口。
        self.services = SimpleNamespace(projection=SimpleNamespace(runtime=projection.runtime)) if hasattr(projection, 'runtime') else None
        self.runtime = getattr(projection, 'runtime', None)
        self.source = _BusinessRosterSource(actor.owner_id, actor.source_thread_id)
        self.space_root = service.spaces.owner_root
        self.spaces_enabled = service.spaces.enabled
        self.catalog = None
        self._list_space_visibility = None

    def _actor(self, actor):
        if actor is not self.source or actor.owner_id != self.host.home_paths.owner_id:
            raise PermissionError('OWNER_MISMATCH')
        source = self.store.threads.require(actor.source_thread_id)
        if source.owner_id != actor.owner_id:
            raise PermissionError('OWNER_MISMATCH')
        return source

    def _space(self, space_id, actor):
        visibility = self._list_space_visibility
        if visibility is None or space_id is None:
            return self._require_space(space_id, actor)
        if space_id not in visibility:
            visibility[space_id] = _roster_space_visible(self._require_space, space_id, actor)
        return None

    def _require_space(self, space_id, actor):
        self._actor(actor)
        if space_id is None:
            return None
        if not self.spaces_enabled or not getattr(self.host.config, 'business_spaces_enabled', False):
            raise BusinessError('BUSINESS_NOT_ENABLED')
        if self.catalog is None:
            self.catalog = BusinessSpaceService(self.space_root, owner_id=actor.owner_id, enabled=True)
        row = self.catalog._space(self.catalog._read(), space_id)
        if row['owner_id'] != actor.owner_id or row['space_id'] != space_id or row['state'] != 'active':
            raise BusinessError('RESOURCE_NOT_FOUND')

    def _execution_view(self, thread):
        if self.runtime is None:
            return super()._execution_view(thread)
        return _projected_background_execution(self.store, self.runtime, thread)

    def read(self, action, params, projection_only):
        if action == 'background_agents.list':
            if params.get('space_id'):
                return self.list(params, actor=self.source, projection_only=projection_only)
            # 无空间筛选的名册只发布仍可用的归属。单次构建的裁决不留给下一轮。
            build = copy(self)
            visibility = build._list_space_visibility = {}
            result = build.list(params, actor=build.source, projection_only=projection_only)
            result['items'] = [row for row in result['items'] if row.get('space_id') is None
                               or visibility.get(row['space_id'], False)]
            return result
        return self.get(params['agent_id'], actor=self.source, projection_only=projection_only)


def _native_business_read_view(server):
    with _BUSINESS_VIEW_INIT:
        view = getattr(server, 'business_read_view', None)
        if view is None:
            view = server.business_read_view = register_gateway_read_view(server.paths, ReadView('business_roster',
                refresh_interval_seconds=_BUSINESS_VIEW_REFRESH_SECONDS,
                export_dir=Path(server.paths.root) / 'read_views'))
        return view


def _business_view_prefix(store, owner_id):
    return '\x1f'.join((str(store.storage.root), str(owner_id), ''))


def _encode_view_cursor(scope, generation, source_cursor):
    payload = json.dumps([scope, generation, source_cursor], separators=(',', ':')).encode()
    # scope 只作为签名输入，不把本地路径或原身份放进公开游标。
    opaque = json.dumps([generation, source_cursor], separators=(',', ':')).encode()
    tag = hmac.digest(_BUSINESS_CURSOR_KEY, payload, hashlib.sha256)
    return base64.urlsafe_b64encode(tag + opaque).decode()


def _decode_view_cursor(token, scope, generation):
    try:
        encoded = base64.urlsafe_b64decode(token)
        given_generation, source_cursor = json.loads(encoded[32:])
        payload = json.dumps([scope, given_generation, source_cursor], separators=(',', ':')).encode()
        expected = hmac.digest(_BUSINESS_CURSOR_KEY, payload, hashlib.sha256)
        if hmac.compare_digest(encoded[:32], expected) and given_generation == generation and isinstance(source_cursor, str):
            return source_cursor
    except (ValueError, TypeError):
        pass
    raise BusinessError('CURSOR_EXPIRED', details={'reason': 'read_view_scope_or_generation_changed'})


def _business_view_call(services, service, action, params, actor, call, *, target_id=None, preflight_space=None):
    view = getattr(getattr(services, 'host', None), 'business_read_view', None)
    if action not in _BUSINESS_VIEW_ACTIONS or view is None:
        return call(params, False)
    owner = services.owner_id
    storage = service.store.storage
    if not storage.root.is_dir():
        raise BusinessError('RESOURCE_NOT_FOUND', details={
            'reason': 'read_view_owner_store_missing', 'next_action': '检查当前会话所属用户目录'})
    requested_space = params.get('space_id') if action == 'background_agents.list' else None
    source = str(actor.source_thread_id)
    prefix = _business_view_prefix(service.store, owner)
    query = {key: value for key, value in params.items() if key != 'cursor'}
    scope = '\x1f'.join((prefix, action, source, json.dumps(query, sort_keys=True)))
    first_scope = scope
    source_params = dict(params)
    if cursor := params.get('cursor'):
        generation = view.generation(first_scope)
        source_cursor = _decode_view_cursor(cursor, first_scope, generation)
        source_params = {**params, 'cursor': source_cursor}
        scope += '\x1f' + cursor

    catalog_path = getattr(getattr(service, 'spaces', None), 'state_path', None)
    catalog_paths = (catalog_path, catalog_path.parent) if catalog_path is not None else ()
    if requested_space is not None and preflight_space is not None:
        preflight_space(requested_space, actor)

    def build():
        result = call(source_params, True)
        coverage = result.get('coverage') or (result.get('scheduling') or {}).get('coverage') or 'unknown'
        return result, str(coverage)

    index_paths = service.read_view_index_paths()

    def stamp():
        return directory_stamp((
            storage.threads_dir,
            storage.session_tasks_dir,
            storage.background_claims_dir,
            storage.guidance_dir,
            storage.wake_queue_dir,
            storage.wake_quarantine_dir,
            *catalog_paths,
            *index_paths,
        ))

    snapshot, meta = view.read(scope, build, stamp=stamp, owner=owner,
                                       reader=source if action == 'background_agents.list' and not params.get('cursor') else None)
    if action == 'background_agents.get' and snapshot is None:
        raise BusinessError('READ_VIEW_' + str(meta['state']).upper(), details={**meta,
            'next_action': '稍候重新查询当前目标，直到视图发布或返回可核错误'})
    if params.get('cursor') and view.generation(first_scope) != generation:
        raise BusinessError('CURSOR_EXPIRED', details={'reason': 'read_view_generation_changed_during_read'})
    result = snapshot.data if snapshot is not None else {'items': [], 'next_cursor': None, 'coverage': 'unknown'}
    if params.get('cursor') and result.get('coverage') == 'expired':
        raise BusinessError('CURSOR_EXPIRED', details={'reason': 'read_view_source_projection_changed'})
    if action == 'background_agents.list':
        spaces = set()
        if requested_space is not None:
            service._space(requested_space, actor)
            spaces.add(requested_space)
        rows = result['items']
        result['items'] = _current_roster_rows(service, actor, rows, spaces=spaces)
        if len(result['items']) != len(rows):
            result['coverage'] = 'partial'
            meta = {**meta, 'state': 'stale', 'coverage': 'partial'}
        if not params.get('cursor') and meta['state'] != 'ready':
            _reflect_own_roster_creations(view, service, actor, owner, source, params, result, spaces=spaces)
        if result.get('next_cursor'):
            generation = generation if params.get('cursor') else snapshot.generation
            result['next_cursor'] = _encode_view_cursor(first_scope, generation, result['next_cursor'])
    elif action == 'background_agents.get':
        cached = result['agent']
        if target_id is not None and cached['agent_id'] != target_id:
            raise BusinessError('RESOURCE_NOT_FOUND', details={'reason': 'read_view_target_identity_changed'})
        current = service.current_roster_identity(cached['agent_id'], actor)
        if current is None or current['space_id'] != cached.get('space_id'):
            raise BusinessError('RESOURCE_NOT_FOUND', details={'reason': 'read_view_target_identity_changed'})
        service._space(current['space_id'], actor)
        if (cached['revision'], cached['selection_revision']) != (current['revision'], current['selection_revision']):
            # 对象身份的 CAS 只发布本次核过的规范字段。工作观察继续由视图发布，并标明旧帧覆盖不全。
            scheduling = {**result['scheduling'], 'state': 'unknown', 'coverage': 'partial',
                          'reason_code': 'READ_VIEW_STALE'}
            result = {**result, 'agent': current, 'scheduling': scheduling}
            meta = {**meta, 'state': 'stale', 'coverage': 'partial'}
    if result.get('coverage') not in {'complete', 'partial', 'expired', 'unknown'} and 'coverage' in result:
        result['coverage'] = 'unknown'
    return {**result, 'read_view': meta}


def _current_roster_rows(service, actor, rows, *, spaces):
    visible = []
    fenced = set()
    for row in rows:
        current = service.store.threads.load_background_identity(row['agent_id'], owner_id=actor.owner_id)
        if current is None or current.space_id != row.get('space_id'):
            continue
        space = current.space_id
        if space in fenced:
            continue
        if space and space not in spaces:
            if not _roster_space_visible(service._space, space, actor):
                fenced.add(space)
                continue
            spaces.add(space)
        visible.append(row)
    return visible


def _reflect_own_roster_creations(view, service, actor, owner, reader, params, result, *, spaces):
    _, references = view.write_references(owner, reader)
    prefixed = []
    seen = {row['agent_id'] for row in result['items']}
    for reference in reversed(references):
        if reference in seen:
            continue
        row = service.current_roster_identity(reference, actor)
        if row is None or ('space_id' in params and row.get('space_id') != params['space_id']):
            continue
        if params.get('name') and row.get('name') != params['name']:
            continue
        if params.get('lifecycle', 'all') not in {'all', row.get('identity_state')}:
            continue
        space = row.get('space_id')
        if space not in spaces:
            try:
                if not _roster_space_visible(service._space, space, actor):
                    continue
            except BusinessError as error:
                if error.code == 'BUSINESS_ACCESS_DENIED':
                    continue
                raise
            spaces.add(space)
        prefixed.append(row)
        if len(prefixed) >= params.get('limit', 50):
            break
    if prefixed:
        result['items'] = (prefixed + result['items'])[:params.get('limit', 50)]
        # 分页继续只能使用同一个已发布世代，混合点读后由客户端刷新首页。
        result['next_cursor'] = None
        result['coverage'] = 'partial'


def _note_business_write(service, actor, *, action='', result=None):
    store = getattr(service, 'store', None)
    view = getattr(getattr(service.services, 'host', None), 'business_read_view', None)
    if store is None or view is None:
        return
    owner = str(getattr(actor, 'owner_id', '') or '')
    writer = str(getattr(actor, 'source_thread_id', '') or '') if action == 'background_agents.create' else ''
    reference = (result.get('agent') or {}).get('agent_id', '') if writer and isinstance(result, dict) else ''
    view.note_write(_business_view_prefix(store, owner), writer=writer or None, owner=owner, reference=reference)


def _send_list_method_busy(handler, request_id, decision):
    reason = {
        'method_capacity': '此查询方法的并发席位已满',
        'owner_capacity': '当前所有者在此查询方法上的并发席位已满',
        'control_workers_reserved': '名册已用尽可分配工人，其余工人保留给控制操作',
    }[decision['reason']]
    next_action = f'等待 Retry-After 指定的 {_LIST_METHOD_RETRY_AFTER_SECONDS} 秒，然后只发起一次相同查询。'
    details = [{'key': key, 'value': value} for key, value in {
        **decision, 'next_action': next_action, 'retry_after_seconds': _LIST_METHOD_RETRY_AFTER_SECONDS,
    }.items()]
    body = json.dumps(_response(request_id, error={'code': 'GATEWAY_LIST_BUSY',
        'message': f'{reason}，本次查询尚未开始。{next_action}', 'retryable': True,
        'details': details}, effect='not_started'), ensure_ascii=False).encode('utf-8')
    handler.close_connection = True
    handler.send_response(503)
    handler.send_header('Content-Type', 'application/json; charset=utf-8')
    handler.send_header('Content-Length', str(len(body)))
    handler.send_header('Retry-After', str(_LIST_METHOD_RETRY_AFTER_SECONDS))
    handler.send_header('Connection', 'close')
    handler.end_headers()
    handler.wfile.write(body)


def _business_read_scope(handler, action):
    if type(action) is str:
        try:
            spec = resolve_business_action_spec(action)
        except HostAPIError:
            # 未知动作仍由原入口生成业务错误信封。
            pass
        else:
            if spec.metadata["effect"] == "read":
                from .http_service import cooperative_http_read

                return cooperative_http_read(handler)
    return nullcontext()


def _native_business_request_context(handler, server):
    if not _native_source(handler):
        return None
    context, services = native_business_context(handler, server)
    from .business_ui_http import enforce_browser_request_token

    enforce_browser_request_token(handler, server, context, services)
    return context, services


def handle_client_business(handler, server):
    from .http_service import HTTPReadDeadlineExpired

    seat = None
    request_id = 'invalid-request'
    try:
        binding = _native_business_request_context(handler, server)
        if binding is None:
            return
        context, services = binding
        request = _native_json(handler)
        action = request.get('action') if type(request) is dict else None
        if type(action) is str and action in _LIST_METHODS:
            # 公平键取认证后解析出的 owner；工人数取本服务器通用池，用于控制预留。
            owner = str(getattr(context, 'owner_id', '') or '')
            # Handler.server 是实际监听池，server 参数是 Gateway 运行时外壳。
            workers = getattr(getattr(handler, 'server', server), 'max_request_workers', None)
            decision = _LIST_ADMISSION.admit(action, owner, workers if type(workers) is int else None)
            if decision is not None:
                request = validate_object(request, resolve_business_action_spec(action).native_request_schema)
                incoming_id = request['request_id']
                if is_opaque_id(incoming_id, kind='request_id') and redact_diagnostic_text(incoming_id) == incoming_id:
                    request_id = incoming_id
                context_facts = _business_request_facts(context, services, request['params'])
                context.check(action, context_facts)
                _send_list_method_busy(handler, request_id, decision)
                return
            seat = (action, owner)
        with _business_read_scope(handler, action):
            status, response = execute_business(request, context, services)
    except HTTPReadDeadlineExpired:
        candidate = request.get("request_id")
        if is_opaque_id(candidate, kind="request_id") and redact_diagnostic_text(candidate) == candidate:
            request_id = candidate
        status = 503
        response = _response(request_id, error={
            "code": "GATEWAY_HTTP_READ_DEADLINE_EXPIRED",
            "message": "只读查询超过请求时限，查询已停止，未提交业务变更。请重新发起查询。",
            "retryable": True,
            "details": [],
        }, effect="not_started")
    except (HostAPIError, BusinessError) as error:
        code, status, effect = _error_code(error)
        response = _response(request_id, error={'code': code, 'message': code,
            'retryable': status == 503, 'details': _error_details(error)}, effect=effect)
    finally:
        if seat is not None:
            _LIST_ADMISSION.leave(*seat)
    handler._send_json(status, response)


# LLM: 首帧仍在handler鉴权并写出；detach后仅独立writer推进和关闭迭代器，失败由未移交方清理。
# 函数用途: 保留原NDJSON协议，并在启用原生流池时移交长连接以释放HTTP线程。
def handle_client_business_stream(handler, server):
    """首帧成功后才发头；可选移交只改变运输所有权，不改变实时授权和事件编码。"""
    import socket
    from importlib import import_module
    from itertools import chain

    from ..plugin_host.business_actions import business_stream_available
    from .business_stream_pool import NativeStreamStopped, stream_services_view
    headers_sent = False
    iterator = None
    ticket = sock = None
    detached_fd = None
    handed_off = False
    try:
        binding = _native_business_request_context(handler, server)
        if binding is None:
            return
        context, services = binding
        request = validate_object(_native_json(handler), standalone_schema(business_schema_bundle()['stream_request_schema']))
        context.check('events.list', request)
        services._refresh_native_observation_if_needed()
        if not business_stream_available():
            raise HostAPIError('HOST_NOT_READY', 503)
        pool = getattr(server, 'business_stream_pool', None)
        if pool is not None:
            home = services.host.home_paths
            ticket = pool.reserve((home.owner_id, str(home.owner_home_dir)))
            if ticket is None:
                # 原JSON发送器没有附加响应头接口，此处保留同样编码并补充重试提示。
                body = json.dumps({'error': {'code': 'GATEWAY_STREAM_BUSY'}}, ensure_ascii=False).encode('utf-8')
                handler.send_response(503)
                handler.send_header('Content-Type', 'application/json; charset=utf-8')
                handler.send_header('Content-Length', str(len(body)))
                handler.send_header('Retry-After', '1')
                handler.send_header('Connection', 'close')
                handler.end_headers()
                headers_sent = True
                handler.wfile.write(body)
                return
        stream = import_module('agent_py_agent.agent.gateway_parts.business_event_stream').stream_business_events(
            request, authenticated_context=context,
            services=stream_services_view(services, ticket))
        iterator = stream.events()
        event_schema = standalone_schema({'$ref': '#/$defs/EventView'})
        try:
            first = validate_object(next(iterator), event_schema)
        except StopIteration:
            raise HostAPIError('CAPABILITY_DENIED', 403) from None
        context.check('events.list', request)
        handler.send_response(200)
        handler.send_header('Content-Type', 'application/x-ndjson; charset=utf-8')
        handler.send_header('Cache-Control', 'no-store')
        handler.send_header('Connection', 'close')
        handler.end_headers()
        headers_sent = True
        # 校验与编码闭包由原适配器持有，流池不认识业务schema。
        # LLM: 每个后续事件仍重新检查本次请求权限，不能缓存首帧授权结果。
        # 函数用途: 在writer写出前复核原业务授权。
        def check(event):
            context.check('events.list', request)

        # LLM: 沿用原事件schema及NDJSON编码，禁止流池另造帧格式。
        # 函数用途: 校验并编码一个原生业务事件。
        def encode(event):
            event = validate_object(event, event_schema)
            return (json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')

        if ticket is not None:
            check(first)
            handler.wfile.write(encode(first))
            handler.wfile.flush()
            handler.close_connection = True
            detached_fd = handler.connection.detach()
            sock = socket.socket(fileno=detached_fd)
            detached_fd = None
            sock.settimeout(pool.write_timeout_seconds)
            ticket.attach(sock)
            pool.submit(ticket, sock, iterator, encode, check)
            handed_off = True
        else:
            for event in chain((first,), iterator):
                check(event)
                handler.wfile.write(encode(event))
                handler.wfile.flush()
    except (HostAPIError, BusinessError) as error:
        if not headers_sent:
            code, status, _ = _error_code(error)
            handler._send_json(status, {'error': {'code': code}})
    except (NativeStreamStopped, BrokenPipeError, ConnectionError):
        pass
    except (OSError, ValueError, TypeError, RuntimeError):
        if not headers_sent:
            handler._send_json(503, {'error': {'code': 'HOST_NOT_READY'}})
    finally:
        try:
            if not handed_off:
                try:
                    close = getattr(iterator, 'close', None)
                    if callable(close):
                        close()
                finally:
                    try:
                        if sock is not None:
                            try:
                                sock.shutdown(socket.SHUT_RDWR)
                            except OSError:
                                pass
                            sock.close()
                        elif detached_fd is not None:
                            try:
                                socket.close(detached_fd)
                            except OSError:
                                pass
                    finally:
                        if ticket is not None:
                            ticket.release()
        finally:
            handler.close_connection = True


def _local_native_approval_paths(host):
    """为本地模型服务解析可信且就绪的 Gateway 路径；非主用户不越过 owner 目录探测主网关目录。"""
    explicit = getattr(host, 'business_v13_gateway_paths', None)
    if explicit is not None and getattr(explicit, 'processing', None) is not None:
        return explicit
    current_run = getattr(host, '_current_run_params', None)
    if current_run is not None:
        from ..artifacts.registry_provenance import gateway_root_from_host_params
        from .paths import gateway_paths_from_root

        root = gateway_root_from_host_params(host, current_run)
        if root is not None:
            return gateway_paths_from_root(root)
    home = getattr(host, 'home_paths', None)
    is_main = getattr(home, 'owner_provider', None) == 'local' and getattr(home, 'owner_kind', None) == 'main'
    if is_main and getattr(host, 'root', None) is not None and getattr(getattr(host, 'config', None), 'gateway_workspace', None):
        from .paths import gateway_paths

        try:
            candidate = gateway_paths(host)
        except (AttributeError, OSError, PermissionError, TypeError, ValueError):
            return None
        if candidate.processing.is_dir():
            return candidate
    return None


# LLM: 缓存仅属于这个live host，来源快照保留对象身份而非可变对象的相等比较；不保存actor或授权决定。
# 函数用途: 在owner、canonical home、配置和原服务来源不变时复用本地业务服务。
def _local_business_services(host):
    lock = vars(host).setdefault('_local_business_services_lock', RLock())
    with lock:
        store = getattr(host, 'conversation_store', None)
        storage = getattr(store, 'storage', None)
        root = getattr(storage, 'root', None)
        key = (host.home_paths.owner_id, Path(host.home_paths.owner_home_dir).resolve(),
            bool(getattr(host.config, 'business_spaces_enabled', False)),
            getattr(host, '_business_host_ports_wired', False),
            Path(root).resolve() if root is not None else None)
        sources = (host.config, store, storage, getattr(store, 'session_tasks', None),
            getattr(store, 'threads', None), *(getattr(host, name, None) for name in (
                'business_projection', 'business_reference_reader', 'business_active_references',
                'business_governance', 'business_background', 'business_capabilities', 'business_subscriptions',
                'business_context_provider', 'workflow_engine_factory', 'workflow_agent_steps',
                'business_approval_decider', 'business_v13_providers', 'business_v13_clock',
                'business_v13_gateway_paths',
                'business_space_reference_resolver', 'business_workflow_reference_reader',
                'task_business_context', 'business_operation_store')), *workflow_port_source(host))
        cached = getattr(host, '_local_business_services_cache', None)
        if (cached is None or cached[0] != key or cached[2].host is not host
                or any(previous is not current for previous, current in zip(cached[1], sources))):
            cached = (key, sources, BusinessServices(host))
            host._local_business_services_cache = cached
        services = cached[2]
        if bool(getattr(host.config, 'business_spaces_enabled', False)):
            services._prepare_live_ports()
            if services._default_projection and isinstance(services.projection, BusinessObservationService):
                from .business_api_v13_readers import native_approval_readers

                approval_paths = _local_native_approval_paths(host)
                readers = (
                    native_approval_readers(host, approval_paths, host.home_paths.owner_id, store)
                    if approval_paths is not None else {}
                )
                if readers:
                    services.projection.readers.update(readers)
                else:
                    services.projection.readers.pop('approvals', None)
                    services.projection.readers.pop('approvals.get', None)
        return services


def _model_business_actor(host):
    """本地业务身份取当前规范线程；外部来源仍沿原冻结发起人校验。"""
    from ..conversation.channels import LOCAL_PRIVATE_CHANNELS
    from ..conversation.execution_threads import EXECUTION_ORIGIN_KEY, execution_origin_thread
    from ..conversation.host_actor import HostChannelActor, current_actor_for_child

    actor = current_actor_for_child(host)
    if actor is not None:
        return actor
    current = getattr(host, '_current_run_params', None)
    thread_id = str((getattr(current, 'task_attributes', None) or {}).get('conversation_thread_id') or '')
    if not thread_id:
        return None
    home = host.home_paths
    if home.owner_provider != 'local' or home.owner_kind not in {'main', 'user'}:
        raise HostAPIError('CAPABILITY_DENIED', 403)
    thread = host.conversation_store.threads.require(thread_id)
    source = execution_origin_thread(host.conversation_store.threads.require, thread)
    if any(row.owner_id != home.owner_id or Path(row.owner_home).resolve() != Path(home.owner_home_dir).resolve()
           for row in (thread, source)):
        raise HostAPIError('RESOURCE_NOT_FOUND', 404)
    binding = next((row for row in source.channel_bindings if row.channel in LOCAL_PRIVATE_CHANNELS), None)
    reference = thread.metadata.get(EXECUTION_ORIGIN_KEY)
    if reference is not None:
        frozen = reference['binding']
        binding = next((row for row in source.channel_bindings
            if row.channel in LOCAL_PRIVATE_CHANNELS and
            (row.channel, row.channel_conversation_id, row.channel_user_id) ==
            (frozen['channel'], frozen['conversation_id'], frozen['actor_id'])), None)
    if binding is None and getattr(current, 'business_context', None) is not None:
        binding = _business_task_sender_binding(host, thread, current.business_context)
    request_id = str(getattr(current, 'request_id', '') or getattr(current, 'run_id', '') or '')
    if binding is None or not request_id:
        raise HostAPIError('CAPABILITY_DENIED', 403, message=(
            'BUSINESS_ACTOR_SOURCE_MISSING。当前执行缺少原本地会话绑定或请求标识。'
            '操作尚未开始，请核对原执行来源后重试。'))
    return HostChannelActor(home.owner_id, source.thread_id, request_id, binding.channel,
        binding.channel_conversation_id, binding.channel_user_id or home.owner_id)


def _business_task_sender_binding(host, thread, context):
    """后台身份/总控执行原业务SessionTask时，沿原派活发送方的规范绑定恢复宿主身份。"""
    from ..conversation.background_team_lifecycle import background_identity
    from ..conversation.channels import LOCAL_PRIVATE_CHANNELS

    if background_identity(thread) is None and thread.metadata.get('business_controller') is not True:
        return None
    store = host.conversation_store
    task = store.session_tasks.require(context.task_id)
    seen = set()
    while True:
        sender = store.threads.require(task.sender_thread_id)
        if (task.task_id in seen or task.target_thread_id != thread.thread_id
                or context.owner_id != host.home_paths.owner_id or sender.owner_id != context.owner_id):
            raise HostAPIError('CAPABILITY_DENIED', 403)
        seen.add(task.task_id)
        binding = next((row for row in sender.channel_bindings if row.channel in LOCAL_PRIVATE_CHANNELS), None)
        if binding is not None or not task.origin_task_id:
            return binding
        parent = store.session_tasks.require(task.origin_task_id)
        if parent.target_thread_id != task.target_thread_id:
            thread = sender
        task = parent


def _model_request_binding(host):
    """读取当前宿主的结构化绑定，不在列表逐项授权时重复读取来源文件。"""
    current = getattr(host, '_current_run_params', None)
    home = host.home_paths
    return (getattr(current, 'request_id', ''), getattr(current, 'run_id', ''), getattr(current, 'task_id', ''),
        getattr(current, 'host_channel_actor', None),
        (getattr(current, 'task_attributes', None) or {}).get('conversation_thread_id'),
        home.owner_id, home.owner_provider, home.owner_kind, str(home.owner_home_dir))


# LLM: 每次调用重新读取来源并发行上下文；本地列表逐项只复核当前绑定，外部身份仍沿原实时核验，不缓存跨调用授权。
# 函数用途: 给本地命令和注册模型工具绑定当前调用身份及同宿主业务服务。
def local_business_context(host, *, model=False):
    from ..conversation.channels import LOCAL_PRIVATE_CHANNELS
    from ..conversation.host_actor import HostActorError
    from ..runtime_errors import DataCorruptionError
    actor = None
    current_run = getattr(host, '_current_run_params', None)
    from ..conversation.business_contracts import BusinessExecutionContext
    frozen_business = getattr(current_run, 'business_context', None) if model else None
    if frozen_business is not None:
        if not isinstance(frozen_business, BusinessExecutionContext):
            raise HostAPIError('CAPABILITY_DENIED', 403, message='BUSINESS_CONTEXT_INVALID。当前业务范围不是宿主typed快照，操作尚未开始。')
        if frozen_business.owner_id != host.home_paths.owner_id:
            raise HostAPIError('CAPABILITY_DENIED', 403, message='BUSINESS_CONTEXT_OWNER_MISMATCH。当前宿主与冻结Owner不符，操作尚未开始。')
    repository = getattr(getattr(host, 'subagents', None), 'runtime_db', None)
    run_id, attempt_id = getattr(current_run, 'run_id', ''), getattr(current_run, 'attempt_id', '')
    if model and (frozen_business is not None or run_id and attempt_id):
        # 不信source标签，也不允许丢掉params快照后逃回Owner全域；原执行库仍须与当轮参数精确相等。
        try:
            canonical = repository.business_context_for_execution(owner_id=host.home_paths.owner_id,
                run_id=run_id, attempt_id=attempt_id)
            if canonical != frozen_business:
                raise ValueError('canonical_context_mismatch')
            if canonical is None:
                # None仅表示原始来源确无业务范围；运行副本丢字段不能覆盖原SessionTask的已冻结范围。
                with repository._runtime_connection() as connection:
                    row = connection.execute('SELECT tr.metadata_json FROM agent_runs ar '
                        'JOIN task_runs tr ON tr.task_run_id=ar.task_run_id '
                        'WHERE ar.run_id=? AND ar.current_attempt_id=?', (run_id, attempt_id)).fetchone()
                metadata = json.loads(row['metadata_json'])
                source_ref = metadata.get('session_task_ref')
                if source_ref is not None:
                    source_task = host.conversation_store.session_tasks.require(source_ref)
                    for source_thread in (source_task.sender_thread_id, source_task.target_thread_id):
                        if host.conversation_store.threads.require(source_thread).owner_id != host.home_paths.owner_id:
                            raise ValueError('source_task_owner_mismatch')
                    if source_task.metadata.get('business_context') is not None:
                        raise ValueError('source_task_business_context_missing_in_execution')
        except (AttributeError, OSError, ValueError, TypeError, KeyError, sqlite3.Error, DataCorruptionError) as error:
            raise HostAPIError('CAPABILITY_DENIED', 403, message=(
                'BUSINESS_CONTEXT_EXECUTION_MISMATCH。原执行run/attempt/Owner的业务范围无法核实（'
                + type(error).__name__ + '）；操作尚未开始，请回原任务核对，不能改source标签、丢弃快照或切当前空间绕过。')) from error
    # 当前物理执行task可以不同于继承的逻辑业务Task；上面的canonical session_task_ref才是该关系的权威。
    if model:
        try:
            actor = _model_business_actor(host)
        except HostAPIError:
            raise
        except HostActorError as error:
            raise HostAPIError(error.error_code, 403, message=(
                f'{error} 请在原会话重新发起，让宿主绑定发送者身份。')) from error
        except (ValueError, KeyError, OSError) as error:
            raise HostAPIError('CAPABILITY_DENIED', 403, message=(
                f'BUSINESS_ACTOR_SOURCE_UNREADABLE。原执行来源读取失败（{type(error).__name__}）。'
                '操作尚未开始，请检查原线程及任务记录。')) from error
    local_actor = actor is not None and actor.channel in LOCAL_PRIVATE_CHANNELS
    local_binding = _model_request_binding(host) if local_actor else None
    from .request_space import REQUEST_SPACE_KEY, request_space_for_execution

    def accepted_space():
        snapshot = getattr(current_run, 'host_session_space', None)
        if not model or snapshot is None:
            return None
        if actor is None:
            raise ValueError('受理空间缺少当前宿主发起人')
        return request_space_for_execution({REQUEST_SPACE_KEY: snapshot}, owner_id=host.home_paths.owner_id,
            thread_id=actor.source_thread_id, actor_id=actor.actor_id)

    try:
        selected_space = accepted_space()
    except (ValueError, TypeError, KeyError) as error:
        raise HostAPIError('CAPABILITY_DENIED', 403, message=(
            f'SESSION_SPACE_SOURCE_MISMATCH。受理空间与当前用户、发起人或原会话不一致（{type(error).__name__}）。'
            '操作尚未开始，请在原会话重新发起。')) from error

    def check(action, facts):
        spec = resolve_business_action_spec(action)
        if spec.human_authorization_required:
            return False
        if model:
            if action in {'sessions.space.get', 'sessions.space.set'}:
                # 选择当前会话只属于真实Gateway主回合；子代理与无入站来源的工具宿主不能修改父会话。
                attrs = getattr(current_run, 'task_attributes', None) or {}
                if (getattr(current_run, 'source', '') != 'gateway' or actor is None
                        or actor.source_thread_id != attrs.get('conversation_thread_id')):
                    return False
            if getattr(host, '_current_run_params', None) is not current_run:
                return False
            try:
                if accepted_space() != selected_space:
                    return False
            except (ValueError, TypeError, KeyError):
                return False
            try:
                if local_actor:
                    if _model_request_binding(host) != local_binding:
                        return False
                    current = actor
                else:
                    current = _model_business_actor(host)
            except (HostActorError, ValueError, KeyError, OSError):
                return False
            if current != actor or (current is not None and current.owner_id != host.home_paths.owner_id):
                return False
            if current is None and (host.home_paths.owner_provider != 'local' or host.home_paths.owner_kind != 'main'):
                return False
        if frozen_business is not None and frozen_business.space_id is not None:
            for field, expected in (('space_id', frozen_business.space_id), ('project_ref', frozen_business.project_ref)):
                if field in facts and expected is not None and facts[field] != expected:
                    raise BusinessError('BUSINESS_ACCESS_DENIED', effect_outcome='not_started', details={
                        'reason': 'frozen_task_business_scope_mismatch', 'field_path': '$.params.' + field,
                        'expected': expected, 'actual': facts[field], 'task_id': frozen_business.task_id,
                        'next_action': '当前执行只获原任务冻结范围。继续处理原空间；跨空间工作应由原用户或已授权管理入口另行派活，不能修改当前任务范围重试。',
                    })
        return facts.get('owner_id', host.home_paths.owner_id) == host.home_paths.owner_id

    def session_space_source(action):
        # 该闭包只由本次model=True入口签发；重用actor或一般业务context不能恢复此来源。
        if not check(action, {'owner_id': host.home_paths.owner_id}) or actor is None:
            raise HostAPIError('SESSION_SPACE_SOURCE_REQUIRED', 403,
                message='会话空间操作要求当前已认证的Gateway主回合；请在原会话中调用。')
        return host.conversation_store.threads.require(actor.source_thread_id), actor.actor_id

    context = bind_business_context(host, authorize=check, actor=actor,
        subject_id=actor.actor_id if actor is not None else 'host', business_context=frozen_business,
        selected_space_id=selected_space['space_id'] if selected_space is not None else None)
    if model:
        context = replace(context, session_space_source=session_space_source)
        _ISSUED.add(context)
    return context, _local_business_services(host)


def business_command_request(namespace, text):
    """固定命令族只规范输入；完整request仍由冻结schema校验，不解析自然语言签权。"""
    import shlex
    from uuid import uuid4
    tokens = shlex.split(text)
    operation = tokens[0] if tokens else 'list'
    aliases = {'space': {'list': 'spaces.list', 'get': 'spaces.get', 'create': 'spaces.create'},
               'team': {'list': 'background_agents.list', 'get': 'background_agents.get'}}
    if operation == 'call':
        request = json.loads(text[len('call'):].strip())
    else:
        if operation not in aliases.get(namespace, {}):
            raise HostAPIError('UNSUPPORTED_ACTION')
        params = {}
        if operation in {'get', 'create'}:
            if len(tokens) != 2:
                raise HostAPIError('INVALID_SCHEMA')
            params['name' if operation == 'create' else ('space_id' if namespace == 'space' else 'agent_id')] = tokens[1]
        elif len(tokens) != 1 and tokens:
            raise HostAPIError('INVALID_SCHEMA')
        request = {'action': aliases[namespace][operation], 'request_id': 'cli-' + uuid4().hex, 'params': params}
        if business_action_spec(request['action']).requires_idempotency:
            # 便捷create只发一次；需要跨进程重试时用call显式携带稳定幂等键。
            request['idempotency_key'] = 'cli-' + uuid4().hex
    return request


# LLM: 命令每次重新发行上下文，仅复用同一宿主的owner-bound服务。
# 函数用途: 经统一业务边界执行本地结构化命令。
def run_business_command(host, namespace, text):
    context, services = local_business_context(host)
    return dispatch_business_action(business_command_request(namespace, text), authenticated_context=context, services=services)


def _model_business_schema(schema):
    """同一ActionSpec的模型子集投影；uniqueItems仍由execute_business原schema强制验证。"""
    result = dict(schema)
    if 'uniqueItems' in result:
        result['x-business-unique-items'] = result.pop('uniqueItems')
    for key in ('properties', '$defs', 'definitions'):
        if key in result:
            result[key] = {name: _model_business_schema(child) for name, child in result[key].items()}
    for key in ('items', 'additionalProperties'):
        if isinstance(result.get(key), dict):
            result[key] = _model_business_schema(result[key])
    for key in ('allOf', 'anyOf', 'oneOf'):
        if key in result:
            result[key] = [_model_business_schema(child) for child in result[key]]
    return result


def _business_tool_source_effect(action, status, result, expected_request_id):
    """只在原宿主出口验证完整业务信封后签出源效果旁证，不解析工具或错误正文。"""
    from ..plugin_host.business_action_specs import business_schema_bundle, standalone_schema
    from ..tooling.models import source_effect_facts

    if (status < 400 or not isinstance(result, dict)
            or result.get('effect_outcome') not in {'committed', 'running'}
            or result.get('request_id') != expected_request_id
            or result.get('state') != 'failed' or not isinstance(result.get('error'), dict)):
        return {}
    try:
        validate_object(result, standalone_schema(business_schema_bundle()['response_envelope_schema']))
    except HostAPIError:
        return {}
    return source_effect_facts({'source': 'business_host', 'action': action,
        'request_id': result['request_id'], 'operation_id': result['operation_id'],
        'effect_outcome': result['effect_outcome']})


def _business_tool_control_code(code, effect):
    """原业务原因与工具控制分列；只有明确写前拒绝才能沿拒绝恢复合同。"""
    if effect not in {'none', 'not_started'}:
        return 'TOOL_OPERATION_OUTCOME_UNKNOWN'
    # 只接受宿主给出的原码；未知码仍交原taxonomy拒绝，不按文本或后缀猜权限。
    return code


_BUSINESS_FIELD_DESCRIPTIONS: dict[str, str] = {
    'access_targets': '工作流声明要访问的外部或受控目标列表。',
    'action': '要执行的业务动作名，须与对应 params 分支合同严格一致。',
    'after_task': '后台代理完成单次任务后的处置策略（如保持待命或自动挂起）。',
    'agent_id': '常驻后台代理ID，从 business_execution(action="background_agents.list"|"background_agents.create") 获取。',
    'alias': '凭据在当前工作流内引用的别名标识。',
    'approval_id': '待决业务审批单ID，从 business_space(action="approvals.list"|"approvals.get") 获取。',
    'arguments': '工作流工具步骤的静态入参键值对象。',
    'arguments_map': '工作流工具步骤从上下文映射入参的字段映射表。',
    'artifact_id': '业务产物ID，从 business_activity(action="artifacts.list") 或资产引用获取。',
    'artifact_ref': '关联的已落盘业务产物引用对象（含 artifacts.list/get 返回的 artifact_id、精确 version_ref 与可选 content_sha256）。',
    'as': 'foreach 迭代步骤在单轮子上下文中绑定的当前元素变量名。',
    'asset_id': '已登记业务资产ID，从 business_space(action="assets.list"|"assets.register") 获取。',
    'asset_refs': '随任务提交一并冻结的业务资产精确版本引用列表（取自 assets.get / assets.versions.list）。',
    'attempt_id': '单次执行尝试ID，从 executions.get 或 executions.list 返回记录获取。',
    'authentication': '凭据绑定的认证机制类型标识。',
    'authorization_ref': '策略变更关联的宿主审批或授权单引用ID（取自 approvals.get）。',
    'automatic_release_scope_ref': '阶段策略自动放行适用的作用域引用标识。',
    'backoff_factor': '步骤重试间隔的指数退避倍率。',
    'batch_size': 'foreach 批处理每批包含的元素数量上限。',
    'binding_id': '界面绑定记录ID，从 business_space(action="interfaces.list"|"interfaces.bind") 获取。',
    'body_markdown': '工作流定义的正文说明与运行指引（Markdown 文本）。',
    'budget_ref': '阶段策略绑定的配额或预算规则引用ID。',
    'candidate_id': '数据源评估候选条目ID。',
    'candidate_ref': '要查看变更对比的候选版本或提案引用ID（取自事件或审批记录）。',
    'channel': '工作流通知步骤投递的目标通道标识。',
    'condition': '步骤执行前置条件表达式或结构化守卫条件。',
    'config': '工作流步骤的附加配置键值对象。',
    'content_sha256': '产物内容的小写十六进制 SHA-256 校验摘要（取自 artifacts.get）。',
    'controller': '界面绑定关联的控制器目标配置（指定默认总控或指定常驻代理）。',
    'controller_agent_id': '接收任务的总控后台代理ID，从 controllers.get/ensure 或 background_agents.list 获取；省略时用空间默认总控。',
    'credential_ref': '宿主凭据库中已登记的不透明凭据引用ID（禁止填入明文密钥）。',
    'credential_refs': '工作流声明绑定的凭据引用列表。',
    'cursor': '分页续读游标，仅原样传入同动作同筛选条件上一页返回的 next_cursor；首页省略，游标过期时从首页重取。',
    'data_sources': '工作流声明依赖的数据源规格列表。',
    'datasource_ids': '工作流启用的已登记数据源ID列表。',
    'decision': '审批或候选评估的裁决结果枚举值。',
    'default_project_ref': '业务空间默认关联的项目引用ID（null 表示不设默认项目）。',
    'default_space_id': '界面绑定默认进入的业务空间ID（取自 spaces.list，null 表示无默认空间）。',
    'definition': '完整的业务工作流结构化定义对象（含 descriptor、steps、edges 等）。',
    'delay_seconds': '步骤首次重试前的等待秒数。',
    'depends_on': '当前步骤依赖的上游步骤 step_id 列表。',
    'description': '对象或步骤的简要用途说明。',
    'descriptor': '工作流元信息描述符（含标识、名称、输入输出契约、数据源与凭据引用）。',
    'disposition': '常驻后台代理退役时的未决工作处置方式（如交接或排空停止）。',
    'edges': '工作流有向边列表，定义步骤间的流转关系。',
    'enabled': '是否启用当前挂载、策略或工作流定义。',
    'endpoint': '受控访问目标的服务端点标识或地址模板。',
    'evaluated_at': '候选数据源完成评估的 ISO-8601 UTC 时间戳。',
    'evaluated_candidates': '数据源选型时已评估的候选源记录列表。',
    'evidence_ref': '支持正式采用该资产版本的审阅或验收证据引用ID。',
    'expected_revision': '乐观并发控制期望修订号（非负整数），须先从对应资源的 get 接口读取当前 revision 后原样传入。',
    'extra': '访问目标的附加受控元数据键值表。',
    'filter': '列表查询的结构化过滤条件对象（按空间、项目、任务、运行或时间窗收窄）。',
    'foreach': '工作流步骤的集合并行/分批迭代配置。',
    'from': 'foreach 迭代读取的数据源集合路径或上游输出引用。',
    'from_step_id': '工作流有向边的起点步骤 step_id。',
    'handoff_agent_id': '退役交接时接管后续工作的常驻后台代理ID（取自 background_agents.list）。',
    'id': '目标节点或工作流描述符的唯一标识ID。',
    'idempotency_key': '写操作幂等键（16..128位字母数字/_/-），重试同一逻辑写请求时保持不变以命中原回执，新操作须换新键。',
    'idempotent': '声明该工具步骤是否具备幂等重放安全性。',
    'include_completed': '是否在返回结果中包含已结束（已完成/失败/取消）的记录。',
    'include_descendants': '取消任务或执行时是否级联取消其派生的下级子任务与子代理。',
    'include_display': '消息列表是否附带面向界面展示的摘要字段。',
    'input_kind': '向后台代理投递消息的类型：message 为普通消息，guidance 为运行中引导提示（均不新建 SessionTask）。',
    'inputs': '工作流输入契约定义或触发工作流运行时的实际输入参数对象。',
    'inputs_map': '步骤输入字段与工作流上下文路径的绑定映射表。',
    'instruction': '派发或追问的具体业务任务指令正文。',
    'io_contract': '工作流输入输出字段类型与可空性契约定义。',
    'kind': '资源、资产或目标节点的分类枚举类型。',
    'label': '工作流连接边上的条件或展示标签。',
    'lifecycle': '按生命周期状态筛选后台代理或工作流（如 active / suspended / retired / recycled）。',
    'limit': '单页最多返回的记录条数。',
    'max_attempts': '步骤包含首次执行在内的最大尝试次数。',
    'max_batch_tokens': 'foreach 单批允许累计的最大估算 Token 预算。',
    'max_bytes': '单次读取日志返回的最大 UTF-8 字节数。',
    'max_depth': '展开代理树时向下递归的最大层级深度。',
    'max_parallel': 'foreach 迭代允许同时并发执行的最大批次数。',
    'metadata': '工作流描述符附带的非敏感自定义元数据键值对象。',
    'method': '访问外部或受控目标时声明的操作/请求方法。',
    'mode': '界面控制器路由模式或工作流清理策略模式。',
    'model_profile_id': '常驻后台代理绑定的模型档位ID，从 business_space(action="model_profiles.list") 获取。',
    'monitors': '资产引用包中关联的监控器标识列表。',
    'mounts': '业务空间挂载的能力包配置列表（按挂载优先级排列）。',
    'name': '资源、空间、资产、后台代理或工作流步骤的显示名称。',
    'next_step_ids': '当前步骤完成后直接流转的下游步骤 step_id 列表。',
    'notification_spec': '工作流通知步骤的通道、目标与模板配置。',
    'nullable_outputs': '允许输出值为 null 的工作流输出字段名列表。',
    'on_batch_error': 'foreach 单批执行失败时的错误处理策略。',
    'on_error': '工作流步骤执行失败时的分支或中止策略。',
    'operation_id': '业务或工具操作回执ID，从写动作返回结果、operations.get 或 tool_calls.list 获取。',
    'origin_task_id': '发起本次再分派的上游源任务ID（取自当前受理的 SessionTask 或 tasks.get）。',
    'orphan_after_days': '无引用工作流判定为孤儿可回收对象前的保留天数。',
    'output_types': '工作流各输出字段名到类型标识的映射表。',
    'outputs': '工作流声明产出的输出字段定义表。',
    'package_ref': '单个能力包引用ID，从 spaces.packages.catalog 或 spaces.packages.list 获取。',
    'package_refs': '能力包引用ID有序列表，各项从 spaces.packages.catalog 或 spaces.packages.list 获取（不可重复）。',
    'params': '与所选 action 分支严格对应的闭合业务参数对象；禁止传入未声明字段。',
    'parent_run_id': '父级执行运行ID，从 executions.list 或 subagents.get 获取。',
    'policy': '要预览或应用的治理策略 / 清理策略结构化配置对象。',
    'policy_ref': '事件订阅关联的投递或限流策略引用ID。',
    'project_ref': '归属项目引用ID（无项目归属时为 null），须与所属空间或原冻结任务一致。',
    'protected': '是否开启工作流防回收保护开关（true 禁止自动回收清理）。',
    'purpose': '业务空间或常驻后台代理的职责与用途说明。',
    'query': '按关键词或名称筛选目录、空间或能力的检索词。',
    'query_scope': '数据源允许查询的范围约束说明。',
    'reason': '执行审批裁决、取消运行或选用候选源的简要原因说明。',
    'refs': '工作流描述符关联的脚本、技能、子工作流与监控资产引用集合。',
    'reply_to_message_id': '所回复的目标消息ID，从 business_execution(action="messages.list") 获取。',
    'request_id': '调用方生成的单次业务请求标识（用于回执对账与日志追踪，不充当权限或幂等键）。',
    'resolution_ref': '恢复挂起工作流运行时引用的审批或人工处理结果ID。',
    'response_ticket': '审批单签发的单次响应票据，须从 approvals.get 返回记录原样读取。',
    'retry_policy': '工作流步骤失败重试次数、退避与可重试错误码策略。',
    'retryable_codes': '允许按重试策略自动重试的错误码列表。',
    'root_agent_id': '要查询代理层级树的根代理ID，从 background_agents.list 或 subagents.list 获取。',
    'routing_instruction': '事件触发订阅投递时附带给目标处理方的路由说明。',
    'run_id': '执行或子代理运行ID，从 executions.list、subagents.list 或任务受理回执获取。',
    'sample_count': '候选数据源评估时抽样核验的样本条数。',
    'schedule_ids': '绑定触发该工作流的定时任务ID列表。',
    'schema_version': '工作流描述符遵循的契约模式版本号。',
    'scope': '业务工作流可见与可执行的空间作用域配置（全局、指定空间列表或私有）。',
    'scope_mode': '工作流作用域模式枚举（如 owner_global、spaces、none 等）。',
    'script_id': '工作流脚本步骤调用的已登记脚本ID。',
    'scripts': '工作流引用的脚本资产ID列表。',
    'selected_space_id': '当前会话选中的业务空间ID（取自 sessions.space.get 或 spaces.list，null 表示未选中）。',
    'since': '按起始时间筛选记录的 ISO-8601 时间戳下界。',
    'skill_dir': '工作流关联的技能目录相对标识。',
    'skill_ids': '步骤显式声明使用的技能ID列表。',
    'skill_tags': '步骤按标签筛选可用技能的标签列表。',
    'skills': '工作流引用的技能资产ID列表。',
    'source_id': '数据源在工作流内的唯一标识ID。',
    'source_ref': '日志读取或事件订阅绑定的精确事件源/运行源引用对象。',
    'space_id': '业务空间ID，从 business_space(action="spaces.list"|"spaces.create") 获取。',
    'space_ids': '作用域包含的业务空间ID列表（各项取自 spaces.list，不可重复）。',
    'state': '按空间状态筛选（如 active / archived）。',
    'status': '凭据绑定当前的可用状态枚举。',
    'step_id': '工作流步骤在同一工作流定义内的唯一标识ID。',
    'steps': '工作流按拓扑组织的所有执行步骤定义列表。',
    'subscription_id': '业务事件订阅ID，从 business_activity(action="subscriptions.list"|"subscriptions.create") 获取。',
    'subworkflow_ref': '子工作流步骤调用的目标工作流引用ID（取自 workflows.list）。',
    'summary': '工作流功能的简明摘要描述。',
    'surface_ref': '外部或本地交互界面入口引用标识（如频道会话或面板入口）。',
    'system': '数据源所属外部或本地系统名称。',
    'tags': '用于分类检索工作流的字符串标签列表。',
    'target': '消息查询、权限核查或通知投递的目标节点引用对象。',
    'target_id': '受控访问目标在其分类下的唯一标识。',
    'task_id': '业务任务ID，从 tasks.assign/tasks.submit 受理回执或 tasks.list 获取。',
    'template': '通知步骤渲染消息所用的模板标识或正文模板。',
    'text': '投递给常驻后台代理或子代理的消息/补充说明正文。',
    'timeout_seconds': '单步执行允许的最大超时秒数。',
    'to_step_id': '工作流有向边的终点步骤 step_id。',
    'tool_name': '工作流工具步骤要调用的规范工具名称。',
    'tool_spec': '工作流工具步骤的工具名、参数与幂等属性规格。',
    'type': '受控访问目标的类型标识。',
    'ui_position': '工作流步骤在可视化画布中的坐标位置对象。',
    'until': '按结束时间筛选记录的 ISO-8601 时间戳上界。',
    'version': '工作流描述符声明的版本号字符串。',
    'version_ref': '精确资产或产物版本引用，从 assets.get、assets.versions.list 或 artifacts.list 获取；禁止写 latest。',
    'workflow_ref': '业务工作流引用ID，从 business_activity(action="workflows.list"|"workflows.create") 获取。',
    'workflow_run_id': '业务工作流运行实例ID，从 workflows.run 回执或 workflow_runs.list 获取。',
    'workflows': '工作流描述符引用的关联子工作流ID列表。',
    'x': '画布节点横坐标数值。',
    'y': '画布节点纵坐标数值。',
}

_BUSINESS_ACTION_FIELD_OVERRIDES: dict[tuple[str, str], str] = {
    ('tasks.assign', 'space_id'): '目标业务空间ID（取自 spaces.list）；省略时自动采用当前会话选中空间，显式传 null 表示无归属空间。',
    ('tasks.assign', 'instruction'): '正式派给指定后台身份的任务指令正文；宿主新建 SessionTask 并冻结其业务上下文，返回 task_id 仅证明已受理。',
    ('sessions.space.set', 'space_id'): '要切换为当前会话默认的业务空间ID（取自 spaces.list）；显式传 null 恢复默认，须带 sessions.space.get 返回的 expected_revision。',
    ('background_agents.messages.send', 'text'): '投递给后台代理的消息或运行引导正文；不新建 SessionTask、不为新工作冻结空间上下文，正式派活请用 tasks.assign。',
}

_BUSINESS_DOMAIN_METADATA: dict[str, dict[str, object]] = {
    'business_space': {
        'category': 'spaces',
        'description': (
            '管理业务空间、包挂载、界面绑定、资产引用、策略和审批；先按action读取对应params合同。'
            '正式采用资产版本须调用独立工具business_assets_versions_accept。读取资产正文用read_business_asset。'
        ),
        'deferred_summary': '管理业务空间、包挂载、界面绑定、资产引用、策略与审批',
        'keywords': (
            '业务空间', '空间', 'space', 'spaces', '/space',
            '当前空间', '选择空间', '切换空间', '恢复默认空间', '/space use', '/space clear', 'sessions.space',
            '挂载', '能力包', '界面绑定', '资产引用', '策略', '审批',
            '创建', '新建', '列出', '列表', '查询', '查看', '修改', '更新', 'system.capabilities',
        ),
        'use_cases': (
            '创建、查看、修改、归档或还原业务空间，以及查看或切换当前会话默认空间',
            '管理空间能力包挂载、界面绑定、资产登记与版本列表、治理策略和审批单',
        ),
        'avoid_when': (
            '正式采用业务资产版本时禁止使用本工具，必须调用独立人工确认工具 business_assets_versions_accept',
            '读取已登记业务资产的 UTF-8 正文页时改用 read_business_asset',
        ),
        'examples': (
            ('spaces.list', {'action': 'spaces.list', 'request_id': 'space-list-0001', 'params': {}}),
            ('spaces.create', {
                'action': 'spaces.create',
                'request_id': 'space-create-0001',
                'idempotency_key': 'space-create-key-0001',
                'params': {'name': '示例业务空间'},
            }),
            ('sessions.space.get', {'action': 'sessions.space.get', 'request_id': 'session-space-0001', 'params': {}}),
        ),
    },
    'business_execution': {
        'category': 'background_agents',
        'description': (
            '管理常驻后台代理、正式派活、追问、子代理与执行记录。'
            'tasks.assign创建任务（宿主新建SessionTask并冻结其业务上下文，返回task_id只证明已受理，省略space_id取当前选中空间）；'
            'background_agents.messages.send只投递消息（不新建SessionTask、不为新工作冻结上下文，不代表派活完成）。'
            '一次性并行子任务用create_subagents。'
        ),
        'deferred_summary': '管理常驻后台代理、正式派活、追问、子代理与执行记录',
        'keywords': (
            '后台代理', '常驻代理', 'background_agents', 'team', '/team',
            '后台任务', '派活', '派任务', '分配任务', '布置任务', '交给后台代理', '交给总控', '提交任务',
            '追问', '补充要求', '暂停', '挂起', '恢复', '退役', '还原', '取消',
            '发送消息', '发消息', 'send_message', 'tasks', 'subagents', 'executions', 'agent_tree',
        ),
        'use_cases': (
            '创建、查看、暂停、恢复、退役常驻后台代理或向其投递补充消息/引导',
            '通过 tasks.assign 派给指定后台代理或用 tasks.submit 交给总控，追问任务进度并查看执行与子代理记录',
        ),
        'avoid_when': (
            '不需要常驻后台身份的一次性并行子任务优先用 create_subagents',
            'background_agents.messages.send 只投递消息或补充指导，不能代替 tasks.assign 正式派活',
        ),
        'examples': (
            ('tasks.assign', {
                'action': 'tasks.assign',
                'request_id': 'assign-request-0001',
                'idempotency_key': 'assign-key-00000001',
                'params': {
                    'agent_id': 'thread-bg-example',
                    'space_id': 'space-example',
                    'instruction': '在所派空间内完成任务并回报原task_id。',
                },
            }),
            ('background_agents.messages.send', {
                'action': 'background_agents.messages.send',
                'request_id': 'message-request-0001',
                'idempotency_key': 'message-key-00000001',
                'params': {
                    'agent_id': 'thread-bg-example',
                    'input_kind': 'message',
                    'text': '补充说明；已有任务继续按原范围处理。',
                },
            }),
            ('background_agents.list', {
                'action': 'background_agents.list',
                'request_id': 'bg-list-0001',
                'params': {},
            }),
        ),
    },
    'business_activity': {
        'category': 'business',
        'description': (
            '查询业务事件、日志、操作回执、工具记录、用量和产物，管理订阅，并保留原业务工作流动作。'
            '普通工作流优先用workflows；已有业务请求继续使用本入口，保持request_id、幂等键和原params结构。'
        ),
        'deferred_summary': '查询业务事件、日志、操作回执、工具记录、用量与产物，管理订阅与业务工作流',
        'keywords': (
            '业务事件', '日志', '操作回执', '工具记录', '用量', '产物', '订阅', '业务工作流',
            'events', 'logs', 'operations', 'artifacts', 'subscriptions', 'usage', 'changes', 'tool_calls',
            'workflows', 'workflow_runs', 'workflows.health', 'workflows.health.get', '工作流健康',
        ),
        'use_cases': (
            '查询业务事件、日志、操作回执、工具调用、变更、用量和产物记录',
            '管理业务事件订阅，或执行保留原业务请求信封与 16..128 位幂等键约束的 workflows.* / workflow_runs.* 动作',
        ),
        'avoid_when': (
            '不依赖业务请求信封与业务空间治理的新建普通工作流优先用原生 workflows 工具',
            '读取已授权业务资产的精确版本正文用 read_business_asset',
        ),
        'examples': (
            ('events.list', {'action': 'events.list', 'request_id': 'events-list-0001', 'params': {}}),
            ('operations.get', {
                'action': 'operations.get',
                'request_id': 'op-get-0001',
                'params': {'operation_id': 'op-example-0001'},
            }),
            ('workflows.health.get', {
                'action': 'workflows.health.get',
                'request_id': 'wf-health-0001',
                'params': {'workflow_ref': 'wf-daily'},
            }),
        ),
    },
}


def _business_action_effect(spec) -> str:
    """按冻结业务动作契约返回精确副作用等级；治理裁决与执行动作保持 dangerous。"""
    if spec.action in {'approvals.decide', 'policies.apply', 'assets.versions.accept'}:
        return 'dangerous'
    effect = spec.metadata.get('effect')
    if effect == 'read':
        return 'read_only'
    if effect == 'execute':
        return 'dangerous'
    return 'mutating'


def _annotate_business_schema(node, *, action_name: str | None = None):
    if isinstance(node, list):
        return [_annotate_business_schema(item, action_name=action_name) for item in node]
    if not isinstance(node, dict):
        return node
    updated = dict(node)
    if isinstance(updated.get('properties'), dict):
        new_props = {}
        for prop_name, child in updated['properties'].items():
            child_copy = _annotate_business_schema(child, action_name=action_name)
            if isinstance(child_copy, dict):
                existing = child_copy.get('description')
                if not isinstance(existing, str) or not existing.strip():
                    desc = (
                        _BUSINESS_ACTION_FIELD_OVERRIDES.get((action_name or '', prop_name))
                        or _BUSINESS_FIELD_DESCRIPTIONS.get(prop_name)
                        or f'业务请求字段 {prop_name}。'
                    )
                    child_copy = {**child_copy, 'description': desc}
            new_props[prop_name] = child_copy
        updated['properties'] = new_props
    for defs_key in ('$defs', 'definitions'):
        if isinstance(updated.get(defs_key), dict):
            updated[defs_key] = {
                k: _annotate_business_schema(v, action_name=None)
                for k, v in updated[defs_key].items()
            }
    for sub_key in ('items', 'additionalProperties'):
        if isinstance(updated.get(sub_key), dict):
            updated[sub_key] = _annotate_business_schema(updated[sub_key], action_name=action_name)
    for comb_key in ('oneOf', 'anyOf', 'allOf'):
        if isinstance(updated.get(comb_key), list):
            updated[comb_key] = [
                _annotate_business_schema(branch, action_name=action_name)
                for branch in updated[comb_key]
            ]
    return updated


def _collect_local_def_refs(node, out: set[str]) -> None:
    if isinstance(node, dict):
        ref = node.get('$ref')
        if isinstance(ref, str) and ref.startswith('#/$defs/'):
            name = ref[len('#/$defs/'):].replace('~1', '/').replace('~0', '~')
            if name:
                out.add(name)
        for key, val in node.items():
            if key == '$defs':
                continue
            _collect_local_def_refs(val, out)
    elif isinstance(node, list):
        for item in node:
            _collect_local_def_refs(item, out)


def _merge_common_field_shapes(shapes: list[dict], description: str) -> dict:
    from ..plugin_host.schemas import canonical_json

    seen: set[str] = set()
    distinct: list[dict] = []
    for shape in shapes:
        stripped = {k: v for k, v in shape.items() if k != 'description'}
        sig = canonical_json(stripped)
        if sig not in seen:
            seen.add(sig)
            distinct.append(stripped)
    if len(distinct) == 1:
        return {**distinct[0], 'description': description}
    return {'anyOf': distinct, 'description': description}


def _build_business_domain_model_spec(tool_name: str, specs: tuple):
    from copy import deepcopy

    from ..tooling.models import ToolModelHints, ToolModelSpec

    if not specs:
        raise ValueError(f'{tool_name} 至少需要一个已就绪业务动作')
    meta = _BUSINESS_DOMAIN_METADATA[tool_name]
    raw_defs: dict[str, dict] = {}
    branches: list[dict] = []
    req_id_shapes: list[dict] = []
    idem_shapes: list[dict] = []
    rev_shapes: list[dict] = []

    for spec in specs:
        projected = _model_business_schema(spec.native_request_schema)
        branch_defs = projected.pop('$defs', {})
        for def_name, def_val in branch_defs.items():
            if def_name in raw_defs and raw_defs[def_name] != def_val:
                raise ValueError(f'{tool_name} 共享定义冲突: {def_name}')
            raw_defs[def_name] = def_val
        branch = deepcopy(projected)
        if spec.action == 'tasks.assign':
            params_schema = branch['properties']['params']
            params_schema['required'] = [key for key in params_schema['required'] if key != 'space_id']
        props = branch.get('properties', {})
        if isinstance(props.get('request_id'), dict):
            req_id_shapes.append(props['request_id'])
        if isinstance(props.get('idempotency_key'), dict):
            idem_shapes.append(props['idempotency_key'])
        if isinstance(props.get('expected_revision'), dict):
            rev_shapes.append(props['expected_revision'])
        annotated = _annotate_business_schema(branch, action_name=spec.action)
        annotated['properties']['action'] = {
            **annotated['properties']['action'],
            'description': f'固定选择业务动作 {spec.action}。',
        }
        annotated['properties']['params'] = {
            **annotated['properties']['params'],
            'description': f'动作 {spec.action} 的闭合业务参数对象。',
        }
        branches.append(annotated)

    action_names = [spec.action for spec in specs]
    root_props: dict[str, dict] = {
        'action': {
            'type': 'string',
            'enum': action_names,
            'description': _BUSINESS_FIELD_DESCRIPTIONS['action'],
        },
        'params': {
            'type': 'object',
            'description': _BUSINESS_FIELD_DESCRIPTIONS['params'],
        },
        'request_id': _merge_common_field_shapes(
            req_id_shapes or [{'type': 'string', 'minLength': 1, 'maxLength': 128}],
            _BUSINESS_FIELD_DESCRIPTIONS['request_id'],
        ),
    }
    if idem_shapes:
        root_props['idempotency_key'] = _merge_common_field_shapes(
            idem_shapes,
            _BUSINESS_FIELD_DESCRIPTIONS['idempotency_key'],
        )
    if rev_shapes:
        root_props['expected_revision'] = _merge_common_field_shapes(
            rev_shapes,
            _BUSINESS_FIELD_DESCRIPTIONS['expected_revision'],
        )

    root_required = ['action', 'params', 'request_id']
    for opt_field in ('idempotency_key', 'expected_revision'):
        if opt_field in root_props and all(opt_field in b.get('required', ()) for b in branches):
            root_required.append(opt_field)

    initial_refs: set[str] = set()
    _collect_local_def_refs(root_props, initial_refs)
    _collect_local_def_refs(branches, initial_refs)
    reachable_defs: set[str] = set()
    pending = list(initial_refs)
    while pending:
        def_name = pending.pop()
        if def_name in reachable_defs or def_name not in raw_defs:
            continue
        reachable_defs.add(def_name)
        nested: set[str] = set()
        _collect_local_def_refs(raw_defs[def_name], nested)
        pending.extend(name for name in nested if name not in reachable_defs)

    schema: dict[str, object] = {
        'type': 'object',
        'properties': root_props,
        'required': root_required,
        'additionalProperties': False,
        'oneOf': branches,
    }
    if reachable_defs:
        schema['$defs'] = {
            name: _annotate_business_schema(deepcopy(raw_defs[name]), action_name=None)
            for name in sorted(reachable_defs)
        }

    ready_set = set(action_names)
    examples = tuple(
        json.dumps(sample_req, ensure_ascii=False)
        for act, sample_req in meta['examples']
        if act in ready_set
    )
    if not examples:
        examples = (json.dumps(_sample_business_request(specs[0]), ensure_ascii=False),)

    return ToolModelSpec(
        name=tool_name,
        description=str(meta['description']),
        input_schema=schema,
        hints=ToolModelHints(
            category=str(meta['category']),
            keywords=tuple(meta['keywords']),
            use_cases=tuple(meta['use_cases']),
            avoid_when=tuple(meta['avoid_when']),
            examples=examples,
            default_deferred=True,
            deferred_summary=str(meta['deferred_summary']),
        ),
    )


@lru_cache(maxsize=128)
def _cached_business_domain_model_spec(tool_name: str, specs: tuple):
    return _build_business_domain_model_spec(tool_name, specs)


def _business_domain_model_spec(tool_name: str, specs: tuple):
    from copy import deepcopy

    from ..plugin_host.business_action_specs import BusinessActionSpec

    if all(type(spec) is BusinessActionSpec for spec in specs):
        return deepcopy(_cached_business_domain_model_spec(tool_name, specs))
    return _build_business_domain_model_spec(tool_name, specs)


def _build_business_accept_model_spec(spec):
    from ..tooling.models import ToolModelHints, ToolModelSpec

    schema = _annotate_business_schema(
        _model_business_schema(spec.native_request_schema),
        action_name=spec.action,
    )
    schema['properties']['staged_file'] = {
        'type': 'object', 'additionalProperties': False,
        'description': '可选。落地直属子任务已写的暂存文件；按其清单提供原 child_run_id 和精确 destination。',
        'required': ['child_run_id', 'destination'],
        'properties': {
            'child_run_id': {'type': 'string', 'minLength': 1, 'description': '清单登记的直属子任务原运行编号。'},
            'destination': {'type': 'string', 'minLength': 1, 'description': '清单登记的准确目标路径，照录原值。'},
        },
    }
    example = {
        'action': 'assets.versions.accept',
        'request_id': 'accept-asset-0001',
        'idempotency_key': 'accept-asset-key-0001',
        'expected_revision': 1,
        'params': {
            'space_id': 'space-example',
            'asset_id': 'asset-example',
            'version_ref': 'ver-0001',
        },
    }
    return ToolModelSpec(
        name='business_assets_versions_accept',
        description=(
            '正式采用业务空间内指定资产版本（assets.versions.accept）；必须携带准确的 space_id、asset_id、'
            'version_ref、当前 expected_revision 与幂等键，且每次执行均须经当前真实人类确认。'
            '交付子任务暂存文件时同时提交 staged_file，父回合会按批准版本校验并落地。'
        ),
        input_schema=schema,
        hints=ToolModelHints(
            category='business',
            keywords=('资产版本采用', '采纳资产', '正式采用', 'assets.versions.accept', 'asset', 'accept'),
            use_cases=('经用户本人明确审阅后，将业务空间内某个候选资产版本正式采用为当前生效版本',),
            avoid_when=('查看资产或新增候选版本请使用 business_space；读取资产正文请使用 read_business_asset',),
            examples=(json.dumps(example, ensure_ascii=False),),
            default_deferred=True,
            deferred_summary='正式采用业务空间内指定资产版本（须本人确认）',
        ),
    )


def _sample_from_schema(node: object, root: dict, field_name: str = '', depth: int = 0):
    if depth > 8 or not isinstance(node, dict):
        return 'example'
    if '$ref' in node and isinstance(node['$ref'], str) and node['$ref'].startswith('#/$defs/'):
        def_name = node['$ref'][len('#/$defs/'):].replace('~1', '/').replace('~0', '~')
        target = (root.get('$defs') or {}).get(def_name, {})
        return _sample_from_schema(target, root, field_name=field_name, depth=depth + 1)
    if 'const' in node:
        return node['const']
    if isinstance(node.get('enum'), list) and node['enum']:
        return node['enum'][0]
    for comb in ('oneOf', 'anyOf'):
        if isinstance(node.get(comb), list) and node[comb]:
            return _sample_from_schema(node[comb][0], root, field_name=field_name, depth=depth + 1)
    kind = node.get('type')
    if isinstance(kind, list):
        kind = next((item for item in kind if item != 'null'), kind[0] if kind else 'string')
    if kind == 'object' or 'properties' in node:
        props = node.get('properties') or {}
        req = node.get('required') or ()
        return {
            key: _sample_from_schema(props.get(key, {}), root, field_name=key, depth=depth + 1)
            for key in req
            if key in props
        }
    if kind == 'array':
        min_items = int(node.get('minItems') or 0)
        if min_items <= 0:
            return []
        item_schema = node.get('items') if isinstance(node.get('items'), dict) else {}
        return [
            _sample_from_schema(item_schema, root, field_name=field_name, depth=depth + 1)
            + (f'-{idx}' if isinstance(_sample_from_schema(item_schema, root, field_name=field_name, depth=depth + 1), str) and idx > 0 else '')
            if isinstance(_sample_from_schema(item_schema, root, field_name=field_name, depth=depth + 1), str)
            else _sample_from_schema(item_schema, root, field_name=field_name, depth=depth + 1)
            for idx in range(min_items)
        ]
    if kind == 'boolean':
        return True
    if kind in {'integer', 'number'}:
        return int(node.get('minimum') or 0)
    if kind == 'null':
        return None
    pattern = str(node.get('pattern') or '')
    if '16,128' in pattern or field_name == 'idempotency_key':
        return 'idem-example-0001'
    if '64' in pattern or 'sha256' in field_name:
        return '0' * 64
    if '\\d{4}-\\d\\d-\\d\\dT' in pattern or field_name in {'since', 'until', 'evaluated_at'}:
        return '2026-01-01T00:00:00Z'
    min_len = int(node.get('minLength') or 1)
    max_len = int(node.get('maxLength') or max(min_len, 32))
    base = f'{field_name.replace("_", "-")}-example' if field_name else 'example-01'
    if len(base) < min_len:
        base = (base + '-' + '0' * min_len)[:min_len]
    return base[:max_len]


def _sample_business_request(spec) -> dict:
    native = spec.native_request_schema
    sample = _sample_from_schema(native, native)
    if isinstance(sample, dict):
        sample['action'] = spec.action
        sample.setdefault('request_id', 'req-example-0001')
        sample.setdefault('params', {})
    return sample if isinstance(sample, dict) else {'action': spec.action, 'request_id': 'req-example-0001', 'params': {}}


def _validation_failure_outcome(tool_name: str, params: object, error: HostAPIError, example_spec, *, extra_hint: str = ''):
    from ..tooling.models import ToolHandlerOutcome

    raw_req_id = params.get('request_id') if isinstance(params, dict) else None
    req_id = raw_req_id if isinstance(raw_req_id, str) and 1 <= len(raw_req_id) <= 128 else 'invalid-request'
    diag = dict(getattr(error, 'details', None) or {})
    field_path = str(diag.get('field_path') or '$')
    constraint = str(diag.get('constraint') or 'schema')
    actual_type = str(diag.get('actual_type') or '')
    expected = diag.get('expected')
    example_dict = _sample_business_request(example_spec)
    example_json = json.dumps(example_dict, ensure_ascii=False)
    base_hint = str(diag.get('next_action') or '请按声明字段约束修正参数后重新调用；本次未开始执行。')
    parts = [f'字段 {field_path} 未通过 {constraint} 校验']
    if actual_type:
        parts.append(f'实际类型={actual_type}')
    if expected is not None:
        parts.append(f'期望={expected}')
    if extra_hint:
        parts.append(extra_hint)
    next_action = f'{"，".join(parts)}。{base_hint} 正确调用示例: {tool_name}({example_json})'[:2048]
    diag['next_action'] = next_action
    error.details = diag
    details_list = _error_details(error)
    envelope = _response(
        req_id,
        error={
            'code': error.code,
            'message': _public_host_error_message(error) or next_action,
            'retryable': False,
            'details': details_list,
        },
        effect='not_started',
    )
    return ToolHandlerOutcome(
        tool_name,
        False,
        json.dumps(envelope, ensure_ascii=False),
        result_envelope={**envelope, 'error_details': {**diag, 'example': example_dict}},
        error_code='TOOL_INVALID_ARGUMENTS',
        reported_error_code=error.code,
        host_error={
            'source': 'business_host',
            'code': error.code,
            'http_status': error.status,
            'next_action': next_action,
        },
        effect_outcome='not_started',
        failure_stage='validation',
        next_action=next_action,
    )


def _validate_business_invocation_request(tool_name: str, specs_by_action: dict, ready_specs: tuple, params: object):
    from ..plugin_host.schemas import reject_identity_injection, validate_tree
    from ..tooling.versioned_input_decoder import business_domain_tool

    fallback_spec = ready_specs[0]
    if type(params) is not dict:
        err = HostAPIError('INVALID_SCHEMA')
        err.details = {
            'field_path': '$',
            'constraint': 'type',
            'expected': 'object',
            'actual_type': type(params).__name__,
        }
        return _validation_failure_outcome(tool_name, params, err, fallback_spec)
    action = params.get('action')
    if type(action) is not str or action not in specs_by_action:
        err = HostAPIError('INVALID_SCHEMA')
        extra_hint = ''
        if type(action) is str:
            try:
                owner_tool = business_domain_tool(action)
            except ValueError:
                owner_tool = ''
            if owner_tool and owner_tool != tool_name:
                extra_hint = f'动作 {action} 归属工具 {owner_tool}，请改调 {owner_tool}'
            elif owner_tool == tool_name:
                extra_hint = f'动作 {action} 在当前宿主尚未就绪，请先用 system.capabilities 核对'
        err.details = {
            'field_path': '$.action',
            'constraint': 'required' if 'action' not in params else ('enum' if type(action) is str else 'type'),
            'expected': list(specs_by_action)[:12] if type(action) is str else 'string',
            'actual_type': 'missing' if 'action' not in params else type(action).__name__,
        }
        return _validation_failure_outcome(tool_name, params, err, fallback_spec, extra_hint=extra_hint)

    spec = specs_by_action[action]
    try:
        try:
            validate_tree(params)
        except ValueError:
            tree_err = HostAPIError('INVALID_SCHEMA')
            tree_err.details = {
                'field_path': '$',
                'constraint': 'maxDepth',
                'expected': 'valid UTF-8 JSON value within depth <= 12',
                'actual_type': 'object',
            }
            raise tree_err from None
        native_schema = spec.native_request_schema
        if (
            spec.action == 'tasks.assign'
            and isinstance(params.get('params'), dict)
            and 'space_id' not in params['params']
        ):
            params_schema = {
                **native_schema['properties']['params'],
                'required': [k for k in native_schema['properties']['params']['required'] if k != 'space_id'],
            }
            native_schema = {
                **native_schema,
                'properties': {**native_schema['properties'], 'params': params_schema},
            }
        validated = validate_object(params, native_schema)
        try:
            reject_identity_injection(
                validated.get('params', {}),
                spec.action.startswith('users.'),
                workflow_definition=spec.action in {'workflows.create', 'workflows.update'},
            )
        except HostAPIError as id_err:
            if not getattr(id_err, 'details', None):
                id_err.details = {
                    'field_path': '$.params',
                    'constraint': 'forbiddenIdentityField',
                    'expected': 'no host identity or raw credential keys in params',
                    'actual_type': 'object',
                }
            raise
    except HostAPIError as error:
        return _validation_failure_outcome(tool_name, params, error, spec)
    return None


# LLM: 注册与执行共用原宿主服务寿命；注册只看就绪状态，不把它缓存成调用授权。
# 函数用途: 将当前就绪业务动作注册到原模型工具目录。
def _inspect_business_tool_receipt(tool, request):
    """原快照中的宿主方法只查原主体/原实参永久回执，不执行原写动作。"""
    if not isinstance(request, dict):
        raise HostAPIError('INVALID_SCHEMA')
    action = request.get('action')
    if action == 'assets.versions.accept' and isinstance(tool, _RegisterBusinessToolsBusinessAcceptTool):
        request = tool._native_request(request)
    specs_by_action = getattr(tool, '_specs_by_action', None)
    if isinstance(specs_by_action, dict):
        if type(action) is not str or action not in specs_by_action:
            raise HostAPIError('INVALID_SCHEMA')
        spec = specs_by_action[action]
    else:
        expected_action = getattr(tool, 'action', None)
        if type(action) is not str or action != expected_action:
            raise HostAPIError('INVALID_SCHEMA')
        spec = resolve_business_action_spec(action)
    if (spec.metadata['implementer'] != 'W1' or not spec.requires_idempotency
            or spec.metadata.get('human_authorization_required')):
        return None
    validate_object(request, spec.native_request_schema)
    context, services = local_business_context(tool._business_host, model=True)
    context.check(spec.action, {'owner_id': services.owner_id, **request['params']})
    result = services.spaces.inspect_receipt(spec.action, request['params'], actor=services.actor(context),
        expected_revision=request.get('expected_revision'), idempotency_key=request['idempotency_key'])
    context.check(spec.action, {'owner_id': services.owner_id, **request['params']})
    return validate_result('operations.get', result) if result is not None else None


def inspect_registered_business_receipt(runtime, request):
    """只认原快照handler的准确宿主方法，不按工具名或模型自报来源接受查账能力。"""
    method = getattr(getattr(runtime, 'handler', None), 'inspect_operation_receipt', None)
    if getattr(method, '__func__', None) is not _inspect_business_tool_receipt:
        return None
    return method(request)


def _execute_registered_business_request(host, tool_name: str, spec, params: dict, invocation=None):
    from ..tooling.models import ToolHandlerOutcome

    action = spec.action
    content_auth_required = spec.metadata.get('content_authorization_required') is True
    try:
        context, services = local_business_context(host, model=True)
        if content_auth_required:
            from ..conversation.business_access import content_authorization_facts

            proof = getattr(invocation, 'human_approval_check', None)
            expected = content_authorization_facts(
                context.owner_id,
                action,
                params['params'],
                params.get('expected_revision'),
            )

            def authorize_content(facts):
                if not callable(proof) or facts != expected:
                    return False
                try:
                    proof()
                except PermissionError:
                    return False
                return True

            context = replace(context, content_authorizer=authorize_content)
            _ISSUED.add(context)
        if action == 'tasks.assign' and isinstance(params.get('params'), dict) and 'space_id' not in params['params']:
            params = {**params, 'params': {**params['params'], 'space_id': context.selected_space_id}}
        status, result = execute_business(params, context, services)
    except HostAPIError as error:
        status, result = error.status, {
            'error': {
                'code': error.code,
                'message': _public_host_error_message(error),
                'details': _error_details(error),
            },
            'effect_outcome': error.outcome,
        }
    code = (result.get('error') or {}).get('code', '')
    effect = result.get('effect_outcome', 'not_started')
    tool_effect = 'not_started' if effect == 'none' else effect if effect in {'not_started', 'unknown'} else 'unknown'
    host_error = {}
    next_action = ''
    if status >= 400 and isinstance(code, str) and re.fullmatch(r'[A-Z][A-Z0-9_]{0,127}', code):
        details = (result.get('error') or {}).get('details') or []
        next_action = next((item.get('value') for item in details
            if isinstance(item, dict) and item.get('key') == 'next_action'
            and isinstance(item.get('value'), str)), '')
        host_error = {
            'source': 'business_host',
            'code': code,
            'http_status': status,
            'next_action': next_action[:2048],
        }
    return ToolHandlerOutcome(
        tool_name,
        status < 400,
        json.dumps(result, ensure_ascii=False),
        result_envelope=result,
        error_code=_business_tool_control_code(code, tool_effect) if status >= 400 else code,
        reported_error_code=code,
        host_error=host_error,
        source_effect=_business_tool_source_effect(action, status, result, params.get('request_id')),
        effect_outcome=tool_effect if status >= 400 else '',
        next_action=next_action[:2048] if status >= 400 else '',
    )


def _business_tool_unchanged(registry, name: str, ready_action_names: tuple | None) -> bool:
    registered = getattr(registry, 'tools', None)
    if isinstance(registered, dict):
        current = registered.get(name)
        if current is not None:
            return ready_action_names is None or getattr(current, '_ready_action_names', None) == ready_action_names
    return hasattr(type(registry), '__contains__') and name in registry


def _business_tool_runtime_policy(effect_resolver, approval_policy):
    return ToolRuntimePolicy(
        effect_resolver=effect_resolver,
        approval_policy=approval_policy,
        sandbox_policy=SandboxPolicy('none'),
        concurrency_policy=ConcurrencyPolicy('serial'),
        idempotency_policy=IdempotencyPolicy('operation'),
        output_policy=OutputPolicy(trust='runtime'),
        resource_scopes=ResourceScopePolicy(mode='declared', static_scopes=('business:current_owner',)),
    )


class _BusinessModelTool(BaseTool):
    inspect_operation_receipt = _inspect_business_tool_receipt

    @staticmethod
    def _native_request(params):
        return params

    def validate_invocation(self, params, context):
        return self._validate_native_request(self._native_request(params))

    def _validate_native_request(self, params):
        return _validate_business_invocation_request(
            self.model_spec.name,
            self._specs_by_action,
            self._ready_specs,
            params,
        )

    def execute(self, params):
        return self._execute(params)

    def execute_scoped(self, params, invocation):
        return self._execute(params, invocation)


class _RegisterBusinessToolsBusinessDomainTool(_BusinessModelTool):
    def __init__(self, agent, domain_name: str, ready_specs: tuple):
        if any(
            s.action == 'assets.versions.accept' or s.metadata.get('content_authorization_required') is True
            for s in ready_specs
        ):
            raise ValueError('正式采用资产版本禁止并入普通业务域工具')
        self._business_host = agent
        self._domain_name = domain_name
        self._ready_specs = tuple(ready_specs)
        self._ready_action_names = tuple(s.action for s in self._ready_specs)
        self._specs_by_action = {s.action: s for s in self._ready_specs}
        self.model_spec = _business_domain_model_spec(domain_name, self._ready_specs)
        by_action = tuple((s.action, _business_action_effect(s)) for s in self._ready_specs)
        self.runtime_policy = _business_tool_runtime_policy(
            EffectResolverPolicy(default_effect='mutating', by_parameter=(('action', by_action),)),
            ApprovalPolicy(),
        )

    def operation_identity_for(self, arguments):
        if isinstance(arguments, dict):
            action = arguments.get('action')
            if type(action) is str and action in self._specs_by_action:
                return 'business_' + action.replace('.', '_')
        return self.model_spec.name

    def model_spec_for_actions(self, actions):
        selected = tuple(s for s in self._ready_specs if s.action in actions)
        if not selected:
            return self.model_spec
        return _business_domain_model_spec(self._domain_name, selected)

    def _execute(self, params, invocation=None):
        rejected = self._validate_native_request(params)
        if rejected is not None:
            return rejected
        spec = self._specs_by_action[params['action']]
        return _execute_registered_business_request(
            self._business_host,
            self.model_spec.name,
            spec,
            params,
            invocation,
        )

class _RegisterBusinessToolsBusinessAcceptTool(_BusinessModelTool):

    def __init__(self, agent, spec):
        if spec.action != 'assets.versions.accept' or spec.metadata.get('content_authorization_required') is not True:
            raise ValueError('独立确认工具仅用于 assets.versions.accept')
        self._business_host = agent
        self.action = spec.action
        self._ready_specs = (spec,)
        self._ready_action_names = (spec.action,)
        self._specs_by_action = {spec.action: spec}
        self.model_spec = _build_business_accept_model_spec(spec)
        self.runtime_policy = _business_tool_runtime_policy(
            EffectResolverPolicy(default_effect='dangerous'),
            ApprovalPolicy('always', require_human=True),
        )

    def operation_identity_for(self, arguments):
        return 'business_assets_versions_accept'

    @staticmethod
    def _native_request(params):
        if isinstance(params, dict) and 'staged_file' in params:
            return {key: value for key, value in params.items() if key != 'staged_file'}
        return params

    def _remember_staged_delivery(self, request, invocation):
        from ..runtime_context import current_subagent_run_id

        host = self._business_host
        current = host._current_run_params
        binder = getattr(current, 'conversation_task_binding_callback', None)
        remember = getattr(binder, 'remember_staged_delivery', None)
        proof = getattr(invocation, 'human_approval_check', None)
        phase = request['staged_file']
        if not callable(remember) or not callable(proof) or current_subagent_run_id(host):
            raise PermissionError('暂存落地需要原 Gateway 父回合与原用户确认')
        proof()
        try:
            child = host.subagents.load(phase['child_run_id'])
        except (FileNotFoundError, ValueError, KeyError) as error:
            raise PermissionError('暂存清单指向的直属子任务不可读取') from error
        if child.owner != host.home_paths.owner_id or child.parent_id not in (current.run_id, current.request_id):
            raise PermissionError('暂存清单不属于本轮父任务')
        row = next((row for row in child.staged_workspace_outputs()
                    if row['destination'] == phase['destination'] and row['files_written']), None)
        if row is None:
            raise PermissionError('未找到子任务清单中已写入的对应暂存文件')
        intent = {**request['params'], **{key: row[key] for key in (
            'child_run_id', 'staging_ref', 'destination', 'sha256')}}
        remember(intent, is_accepted=self._intent_accepted)
        return intent

    # LLM: 只按原资产账判断旧意图的精确版本是否已被采用；读不到原账时抛 PermissionError，由绑定方拒绝替换。
    # 函数用途: 为同目标的新采用意图提供原采用结果核对。
    def _intent_accepted(self, intent):
        keys = ('space_id', 'asset_id', 'version_ref')
        if any(not isinstance(intent.get(key), str) or not intent[key] for key in keys):
            return False
        return self.accepted_workspace_version(**{key: intent[key] for key in keys}) is not None

    # LLM: 仅在原采用确认未产生副作用（not_started）后释放本次意图，且原资产账未显示该版本已被采用；
    #   释放失败只保留旧意图，下一次登记会按原资产账协调，不改变本次拒绝回执。
    # 函数用途: 让被确认拒绝的采用意图不再占住目标或投影为交付义务。
    def _release_rejected_delivery(self, intent):
        from .request_errors import ConversationPersistenceError

        binder = getattr(self._business_host._current_run_params, 'conversation_task_binding_callback', None)
        release = getattr(binder, 'release_staged_delivery', None)
        if not callable(release):
            return
        try:
            if not self._intent_accepted(intent):
                release(intent)
        except (PermissionError, ConversationPersistenceError):
            return

    def accepted_workspace_version(self, *, space_id, asset_id, version_ref):
        """从原业务账核对当前已采用版本，返回原内容哈希和上传预算。"""
        from .business_artifacts_http import UPLOAD_MAX_BYTES

        try:
            context, services = local_business_context(self._business_host, model=True)
            actor = services.actor(context)
            view = services.spaces.call('assets.get', {'space_id': space_id, 'asset_id': asset_id}, actor=actor)
            if view['accepted_version'] != version_ref:
                return None
            project_ref = view['asset']['project_ref']
            content = services.spaces.reference('artifact_version', version_ref, actor=actor,
                space_id=space_id, project_ref=project_ref)
            if content.get('state') != 'available' or content.get('version_ref') != version_ref:
                return None
            digest = content.get('content_sha256')
            if isinstance(digest, str) and re.fullmatch(r'[a-f0-9]{64}', digest):
                return digest, UPLOAD_MAX_BYTES
        except (BusinessError, HostAPIError) as error:
            raise PermissionError(error.code) from error
        return None

    def _execute(self, params, invocation=None):
        from ..tooling.models import ToolHandlerOutcome
        from .request_errors import ConversationPersistenceError

        native_request = self._native_request(params)
        rejected = self._validate_native_request(native_request)
        if rejected is not None:
            return rejected
        intent = None
        if 'staged_file' in params:
            try:
                intent = self._remember_staged_delivery(params, invocation)
            except (PermissionError, ConversationPersistenceError) as error:
                return ToolHandlerOutcome(self.model_spec.name, False,
                    f'暂存清单未登记，原采用未执行。{error}。请核对子任务回执及工作区后重新发起。',
                    error_code='CAPABILITY_DENIED', effect_outcome='not_started')
        outcome = _execute_registered_business_request(
            self._business_host,
            self.model_spec.name,
            self._ready_specs[0],
            native_request,
            invocation,
        )
        if intent is not None and not outcome.ok and outcome.effect_outcome == 'not_started':
            self._release_rejected_delivery(intent)
        return outcome


def register_business_tools(agent):
    """只向原Registry登记已接通的3个业务域工具与独立资产采用工具；原执行、审批、归档和诊断链保持唯一。"""
    if not bool(getattr(agent.config, 'business_spaces_enabled', False)):
        return
    from ..tooling.registry import ToolRegistry
    from ..tooling.versioned_input_decoder import business_domain_actions, business_domain_tool
    from .business_api_v13 import v13_action_spec
    from .business_asset_read import ReadBusinessAssetTool

    services = _local_business_services(agent)
    registry = agent.tools
    candidates: list[BaseTool] = []
    if services.ready('assets.get') and not _business_tool_unchanged(registry, 'read_business_asset', None):
        candidates.append(ReadBusinessAssetTool(agent))

    # 原生扩展只宣告已经接通的明确入口；健康读取复用原有有界服务，不全开V13。
    native_model_actions = ('sessions.space.get', 'sessions.space.set', 'workflows.health.get')
    all_specs = [*business_action_specs().values(), *(v13_action_spec(name) for name in native_model_actions)]
    spec_by_action = {spec.action: spec for spec in all_specs}
    domain_table = business_domain_actions()
    expected_actions = {act for actions in domain_table.values() for act in actions}
    if set(spec_by_action) != expected_actions:
        raise ValueError('业务模型动作全集与冻结路由表不一致')

    for domain_name in ('business_space', 'business_execution', 'business_activity'):
        ready_specs = tuple(
            spec_by_action[act]
            for act in domain_table[domain_name]
            if (
                business_domain_tool(act) == domain_name
                and not (spec_by_action[act].human_authorization_required and services._default_projection)
                and services.ready(act)
            )
        )
        # 已登记且就绪动作不变时，下面的登记循环本就丢弃新建工具；这里先跳过构造，免得每轮重建整份领域 Schema（S3）。
        if ready_specs and not _business_tool_unchanged(registry, domain_name, tuple(s.action for s in ready_specs)):
            candidates.append(_RegisterBusinessToolsBusinessDomainTool(agent, domain_name, ready_specs))
    if services.ready('assets.versions.accept') and not _business_tool_unchanged(
            registry, 'business_assets_versions_accept', ('assets.versions.accept',)):
        candidates.append(_RegisterBusinessToolsBusinessAcceptTool(agent, spec_by_action['assets.versions.accept']))

    if not candidates:
        return
    if isinstance(registry, ToolRegistry):
        # 在同一目录锁内重核并发布变动项。候选构建不持锁，目录提交不进入 MCP 准备路径。
        with registry._tool_catalog_lock:
            updates = {
                tool.model_spec.name: tool
                for tool in candidates
                if not _business_tool_unchanged(
                    registry, tool.model_spec.name, getattr(tool, '_ready_action_names', None))
            }
            if updates:
                registry.update_tools(updates)
        return
    for tool in candidates:
        if not _business_tool_unchanged(registry, tool.model_spec.name, getattr(tool, '_ready_action_names', None)):
            registry.register(tool)
