"""装配领域工具；所有模型调用仍沿原宿主记账。"""
# LLM: 组合工具和宿主受控脚本/数据源回调；目录reader归领域所有，模型请求复用统一准入、账本和供应商边界。
# 模块用途: 装配Owner一等公民工具、本机管理员运行治理和只读目录；注册不创建服务、不触发运行维护。
import functools
import json

from ..capability.self_map_memory import register_memory_section
from ..capability.self_map_skills import register_skill_section
from ..conversation.self_map_context import register_context_section
from ..conversation.self_map_work import register_work_section
from ..plugin_self_map import register_install_sections
from ..tooling.runtime_governance_tool import RuntimeGovernanceTool
from ..tooling.scripts_tool import ScriptsTool
from ..tooling.self_map_mcp import register_mcp_section
from ..tooling.self_map_registry import SelfMapRegistry
from ..tooling.self_map_tool import SelfMapTool
from ..tooling.self_map_tools import register_tool_section
from ..user_space.approval_mode import is_permission_admin
from ..user_space.self_map_paths import register_path_sections
from .self_map_settings import register_setting_sections


# LLM: 活动回合走统一工具账本边界裁决execution_cwd，无活动回合退回构造期有效工作区，不绕过安全门。
# 函数用途: 取得当前Agent回合经宿主校验的实际工作区根目录。
def _active_agent_workspace_root(agent):
    params = getattr(agent, '_current_run_params', None)
    if params is not None:
        from .tool_runtime_ledger import write_boundary_with_runtime_ledger
        cwd = str(write_boundary_with_runtime_ledger(agent, params).get('execution_cwd') or '').strip()
        if cwd:
            return cwd
    return getattr(agent, 'effective_workspace_root', getattr(agent, 'root', None))


# 脚本投递稳定键的版本前缀；编码口径一旦改变必须换版本，旧键仍命中原持久操作。
_SCRIPT_DELIVERY_KEY_VERSION = 'script-delivery.v1'


# LLM: 键只由可信owner、原逻辑run/task与脚本request_key规范编码；不含tool call、attempt、时间、正文、附件或目标，
#   同一业务的重试/新调用复用同一原host-delivery操作。
# 函数用途: 生成脚本投递在原宿主投递账上的稳定版本化幂等键。
def _script_delivery_key(owner_id, run_id, task_id, request_key):
    import hashlib

    encoded = json.dumps([_SCRIPT_DELIVERY_KEY_VERSION, owner_id, run_id, task_id, request_key],
                         ensure_ascii=False, separators=(',', ':'))
    return f"{_SCRIPT_DELIVERY_KEY_VERSION}:{hashlib.sha256(encoded.encode('utf-8')).hexdigest()}"


# LLM: owner/run/task/attempt/会话与渠道目标只在runner创建时由宿主Agent及当前run冻结，回调实参与脚本输出不能替换；
#   无渠道的本地脚本不预先失败，只在exit=0后真正受理意向时才要求目标可用；宿主显式注入的端口优先。
# 函数用途: 返回绑定本次冻结上下文的脚本投递端口，交原宿主持久投递并返回原操作回执。
def _script_delivery_handler(agent, params):
    override = getattr(agent, 'script_delivery_handler', None)
    if callable(override):
        return override
    from ..capability.channel_message_target import resolve_message_target

    frozen = {name: str(getattr(params, name, '') or '') for name in ('request_id', 'run_id', 'task_id', 'attempt_id')}
    owner_id = str(getattr(agent.home_paths, 'owner_id', '') or '')
    attributes = getattr(params, 'task_attributes', None)
    thread_id = str(attributes.get('conversation_thread_id') or '') if isinstance(attributes, dict) else ''
    try:
        channel, target, _owner_root, target_error = resolve_message_target(agent, '')
    except (OSError, ValueError):
        channel, target, target_error = '', '', 'CHANNEL_TARGET_INVALID'

    # LLM: 冻结上下文是唯一权威；当前活动run/attempt或owner已切换、回调run/task不符时拒绝，不改投其它运行或目标。
    # 函数用途: 在脚本exit=0且产物核验后受理一条投递意向，返回原host-delivery操作引用与状态。
    def admit(*, run_id, task_id, request_key, message, attachments, urgent=(), notify=None):
        from ..capability.channel_message_tool import deliver_host_script_intent
        from ..conversation.channels import DeliveryContext, ReplyEnvelope
        from ..scheduler.notice_reach import ScriptReach

        current = getattr(agent, '_current_run_params', None)
        if (not frozen['run_id'] or (run_id, task_id) != (frozen['run_id'], frozen['task_id'])
                or any(str(getattr(current, name, '') or '') != frozen[name] for name in ('run_id', 'task_id', 'attempt_id'))
                or str(getattr(agent.home_paths, 'owner_id', '') or '') != owner_id):
            raise ValueError('SCRIPT_DELIVERY_REQUEST_INVALID: 投递回调与冻结的宿主运行不一致')
        if not isinstance(request_key, str) or not request_key.strip() or not isinstance(message, str):
            raise ValueError('SCRIPT_DELIVERY_REQUEST_INVALID: 投递意向缺少稳定request_key或正文')
        if target_error or not channel or not target:
            raise ValueError(f'{target_error or "CHANNEL_ADAPTER_UNAVAILABLE"}: 当前运行没有可用的宿主投递目标')
        key = _script_delivery_key(owner_id, frozen['run_id'], frozen['task_id'], request_key)
        context = DeliveryContext(channel=channel, target=target, mode='proactive', request_id=frozen['request_id'],
                                  thread_id=thread_id, task_id=frozen['task_id'], idempotency_key=key)
        reach = ScriptReach.of(agent, frozen['task_id'], request_key) if urgent or notify is not None else None
        ring = reach.ring_fields(urgent) if reach is not None else {}
        message, told = reach.queue_people(notify, message, attachments) if notify is not None else (message, {})
        receipt = deliver_host_script_intent(agent, context,
            ReplyEnvelope(content=message, attachments=tuple(attachments), **ring), request_key=request_key)
        if not receipt.get('operation_ref'):
            raise ValueError(f"{receipt.get('error_code') or 'CHANNEL_SEND_FAILED'}: 脚本投递未获宿主原持久受理")
        if reach is not None:
            # 同键已有另一份内容时没有再发，也就没有新的加急结果。
            reach.finish(receipt.get('urgent', ()))
        return {**receipt, **told}

    return admit


# LLM: 只读取一次可信边界，公开scope与执行器共用归一化正根；绝对保护、普通拒写及私密来源独立透传，不从脚本推导授权。
#   有效owner墙取自同一快照，无RunParams或快照缺墙时由唯一权威按宿主agent状态补齐，不读HOME、业务输入或模型参数。
# 函数用途: 冻结本次脚本的正负路径、owner墙、来源擦洗、投递端口及Owner归档配额。
def _script_runtime_options(agent, *, boundary=None):
    from ..common.step_looks import one_step, step_real_directory, step_real_path
    from ..path_access_policy import (
        effective_owner_scope_root,
        host_exclusive_paths,
        host_sandbox_paths,
        task_host_state_paths,
    )
    from ..settings.secret_ref import managed_secret_environment_names
    from ..tooling.write_boundary import SandboxWriteProtection, _boundary_paths
    from .tool_runtime_ledger import _attach_owner_network_scope, write_boundary_with_runtime_ledger

    params = getattr(agent, '_current_run_params', None)
    if boundary is None:
        boundary = write_boundary_with_runtime_ledger(agent, params) if params is not None else {}
    boundary = boundary or {}
    if params is None:
        # 无 RunParams 的原生/定时入口同样复核 owner 网络总开关与出站策略（与工具入口同一判定），不沿空边界开网。
        _attach_owner_network_scope(boundary, agent)
    owner_scope = (str(boundary.get('effective_owner_scope_root') or '').strip() or effective_owner_scope_root(
        agent, context_scope=getattr(params, 'context_scope', 'default'), write_boundary=boundary))
    workspace = (boundary.get('execution_cwd')
                 or getattr(agent, 'effective_workspace_root', getattr(agent, 'root', None)))
    context = None
    read_roots, write_roots, absolute_paths, denied_roots = (), (), (), ()
    if workspace is not None:
        # 仅本次启动声明共用目录。下一次授权即使在同一轮也重新看。
        with one_step():
            workspace = step_real_directory(workspace)
            paths = functools.partial(_boundary_paths, workspace_root=workspace,
                                      workspace_roots=[workspace], resolve=step_real_path)
            read_roots = tuple(dict.fromkeys(paths(boundary.get('allowed_read_roots'))))
            write_roots = tuple(dict.fromkeys(paths(boundary.get('allowed_write_roots'))))
            task_roots = paths([boundary.get('task_root')])
            absolute_paths = tuple(dict.fromkeys([
                *paths(boundary.get('locked_files')), *paths(boundary.get('runtime_install_roots')),
                *(path for task in task_roots for path in task_host_state_paths(task)),
            ]))
            denied_roots = tuple(dict.fromkeys(paths(boundary.get('forbidden_write_roots'))))
        context = {'workspace_root': str(workspace), 'run_id': str(getattr(params, 'run_id', '') or ''),
            'task_id': str(getattr(params, 'task_id', '') or ''), 'effective_path_scope': {
                'read_roots': [str(path) for path in read_roots],
                'write_roots': [str(path) for path in write_roots]}}
    return {'work_context': context,
        'public_read_roots': read_roots, 'extra_write_roots': write_roots,
        'read_scope_mode': ('exact' if str(boundary.get('read_scope_mode') or '').strip().lower() == 'exact' else 'policy'),
        'write_protection': SandboxWriteProtection(absolute_paths=absolute_paths, denied_roots=denied_roots),
        'host_path_protection': host_sandbox_paths(agent.home_paths.root, agent.home_paths.owner_home_dir,
                                                  config=agent.config),
        'host_credential_env_names': managed_secret_environment_names(agent.config),
        'host_exclusive_paths': host_exclusive_paths(agent.home_paths, agent.config),
        'owner_scope_root': owner_scope or None, 'agent_home_root': agent.home_paths.root,
        'delivery_handler': _script_delivery_handler(agent, params),
        'run_out_quota': getattr(agent, 'owner_quota', None),
        # L1：owner/父级网络总开关（含坏权限关网）只能收窄脚本声明，不能被丢成“无出站层”。
        'network_enabled': boundary.get('network_access_mode') != 'disabled',
        # Layer 3：与命令沙箱同一份宿主下发的 owner 出站记录（含子代理封顶）。
        'network_egress': boundary.get('network_egress')}


def bind_scheduled_script_runtime(agent, tool, params, boundary, snapshot):
    """只绑定本次宿主工具副本，复用派发时的工作区和正负根；启动前仍按当前权限和原上界复核出站。"""
    from .tool_runtime_ledger import _attach_owner_network_scope

    if not (isinstance(tool, ScriptsTool) and tool.agent is agent and tool.store is None and tool.runner is None
            and getattr(tool.workspace_root_provider, "func", None) is _active_agent_workspace_root
            and getattr(tool.runner_options_provider, "func", None) is _script_runtime_options):
        return  # 独立注入的工具沿自身工作区和运行器约定，不以外层的边界替换。
    owner_home = tool.owner_home
    if params is not agent._current_run_params or owner_home != agent.home_paths.owner_home_dir:
        raise ValueError("固定脚本的本轮权限范围无法确认，未执行。请核对当前用户和运行。")
    tool.workspace_root = boundary.get("execution_cwd") or agent.effective_workspace_root
    tool.workspace_root_provider = None
    tool.store = tool._store(for_execution=True)

    def options():
        if agent._current_run_params is not params or owner_home != agent.home_paths.owner_home_dir:
            raise ValueError("固定脚本执行身份已变化，未启动。请核对本轮记录。")
        current = dict(boundary)
        _attach_owner_network_scope(current, agent, snapshot, cap_existing=True)
        return _script_runtime_options(agent, boundary=current)

    tool.runner_options_provider = options


# LLM: 仅投递至当前Owner已绑定且支持proactive的同一渠道；无通道返回no_channel，发送异常或失败返回unavailable。
# 函数用途: 将脚本源异常通知接入当前Agent的DeliveryService。
def _agent_im_notifier(agent, notice):
    from ..capability.channel_message_target import resolve_message_target
    from ..conversation.channels import DeliveryContext, ReplyEnvelope
    delivery = getattr(agent, 'delivery_service', None)
    provider, target, owner_root, err = resolve_message_target(agent, '')
    if err or delivery is None or owner_root is None or not target:
        return 'no_channel'
    if not delivery.registry.capabilities_for(provider).proactive:
        return 'no_channel'
    title = str(notice.get('title') or notice.get('event_type') or 'notification')
    import hashlib
    digest = hashlib.sha256(json.dumps({'channel': provider, 'target': target, 'notice': notice}, ensure_ascii=False,
        sort_keys=True, separators=(',', ':'), default=str).encode('utf-8')).hexdigest()
    receipt = delivery.deliver(
        DeliveryContext(channel=provider, target=target, mode='proactive', idempotency_key='asset-im:' + digest),
        ReplyEnvelope(content=f"[{title}] {notice.get('message', '')}".strip()),
    )
    return 'queued' if getattr(receipt, 'delivery_status', '') == 'sent' else 'unavailable'


# LLM: main/user脚本与数据源统一动态读取当前经校验工作区与受限快照；治理仍只给可信管理员，目录开关不扩授权。
# 函数用途: 登记Owner与项目工作区脚本/数据源、管理员治理与目录入口，不刷新或启动领域服务。
def register_self_map(agent):
    if str(getattr(agent.tools, "owner_type", "") or "") in {"main_agent", "user"}:
        owner_home = getattr(getattr(agent, "home_paths", None), "owner_home_dir", None)
        if owner_home is not None:
            ws_provider = functools.partial(_active_agent_workspace_root, agent)
            runner_options = functools.partial(_script_runtime_options, agent)
            im_notifier = functools.partial(_agent_im_notifier, agent)
            agent.tools.register(ScriptsTool(owner_home, agent=agent, workspace_root_provider=ws_provider, im_notifier=im_notifier,
                                             runner_options_provider=runner_options,
                                             run_params_provider=lambda: getattr(agent, '_current_run_params', None)))
            if is_permission_admin(getattr(agent, 'home_paths', None)):
                agent.tools.register(RuntimeGovernanceTool(agent, is_admin=True))
    if not getattr(agent.config, "enable_self_map", True):
        return
    registry = SelfMapRegistry()
    register_path_sections(registry)
    register_tool_section(registry)
    register_skill_section(registry)
    register_install_sections(registry)
    register_mcp_section(registry)
    register_memory_section(registry)
    register_setting_sections(registry)
    register_work_section(registry)
    register_context_section(registry)
    agent.tools.register(SelfMapTool(agent, registry))
