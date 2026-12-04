"""私卡审批只投递实名用户决定，由原等待线程核验并推进持久回执。"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from contextlib import ExitStack
from dataclasses import replace

from ..contracts.tool_approval import ToolApprovalDecision
from ..conversation.approval_transport import (
    is_private_approval_transport_error as is_private_approval_transport_error,
)
from ..conversation.approval_transport import (
    raise_private_approval_transport_error as raise_private_approval_transport_error,
)
from ..conversation.control_commands import ConversationControlResult
from ..runtime_errors import DataCorruptionError, runtime_error_report
from ..user_space.owner_resolver import (
    OwnerIdentity,
    owner_identity_from_config,
    resolve_owner_home,
)
from . import control_operation_service as ops
from .control_service import GatewayControlScope
from .io import _turn_transition_path, write_json_file_atomic
from .permission_bridge import wake_approval_path

_KIND = 'private_tool_approval'
_ACTION_VERSION = 'gateway_private_tool_approval.v1'
_DISPATCH_LOCKS = tuple(threading.Lock() for _ in range(256))


class _ApprovalInputLockBusy(BlockingIOError):
    """审批输入写入前未取得记录锁。"""


# LLM: 只验证同账结构，不验证MAC或当前scope；schema/action是输入而非授权，禁止fields/Params/writer及任意附加字段。
# 函数用途: 拒绝控制账里不完整或越界的私卡决定载荷。
def require_private_approval_action(action):
    if (not isinstance(action, dict)
            or set(action) != {'schema_version', 'reference', 'decision', 'message_id', 'chat_id'}
            or action.get('schema_version') != _ACTION_VERSION or action.get('decision') not in {'approved', 'denied'}
            or any(type(action.get(key)) is not str or not action[key] or len(action[key]) > maximum
                   for key, maximum in [('reference', 8192), ('message_id', 512), ('chat_id', 512)])):
        raise DataCorruptionError('private approval action is invalid')
    return action


# LLM: 只核实际SimpleAgent与原canonical home/config同源；资源身份不授执行权，scope仍由原决定器读取。
# 函数用途: 拒绝冷资源host、外owner或漂移路径，避免回到foreign Agent物化。
def _actual_approval_agent(agent, owner):
    from ..core import SimpleAgent
    if not isinstance(agent, SimpleAgent) or owner_identity_from_config(agent.config) != owner:
        return False
    home = agent.home_paths
    resolved = resolve_owner_home(home.root, owner)
    return (home.owner_provider == owner.provider and home.owner_kind == owner.owner_kind
            and home.owner_id == resolved.owner_id and home.owner_home_dir == resolved.home_dir)


def execute_private_approval(agent, paths, payload, body, *, channel, actor_id):
    from ..conversation.im_tool_approval import resolve_im_tool_approval
    from ..conversation.tool_approval_scope import ToolApprovalScope, tool_approval_scope_is_current

    owner = OwnerIdentity(**payload['owner'])
    scope = GatewayControlScope(actor_id, channel, payload['scope']['thread_id'],
        metadata={'message_id': 'private-approval:' + hashlib.sha256(body['reference'].encode()).hexdigest(),
                  'channel_chat_type': 'p2p', 'channel_chat_id': body['chat_id']}, resolved_owner=owner)
    operation_id, _ = ops.gateway_control_operation_identity(scope, _KIND)
    transition = _turn_transition_path(paths, f'control-operation:{operation_id}')
    sidecar = transition.with_name(transition.name + '.lock')
    stripe = _DISPATCH_LOCKS[int(operation_id[-2:], 16)]
    # 同宿主同步决定与首次准备共用固定条带。已有跨进程操作继续使用原锁。
    with stripe, ExitStack() as locks:
        receipt = ops.read_gateway_control_operation(paths, operation_id, read_only=True)
        has_transition = receipt is not None or os.path.lexists(sidecar)
        if has_transition:
            locks.enter_context(ops.gateway_control_operation_transition(paths, operation_id))
            receipt = ops.read_gateway_control_operation(paths, operation_id, read_only=True)
        if receipt is None:
            expected = ToolApprovalScope(**payload['scope'], agent_name='', active=False)
            if tool_approval_scope_is_current(agent, expected):
                return resolve_im_tool_approval(agent, payload, reference=body['reference'],
                    message_id=str(body['message_id']), chat_id=str(body['chat_id']), decision=body['decision'])
        if not _actual_approval_agent(agent, owner):
            raise ValueError('private approval actual owner agent is unavailable')
        action = require_private_approval_action({'schema_version': _ACTION_VERSION,
            **{key: body[key] for key in ('reference', 'decision', 'message_id', 'chat_id')}})
        digest = ops._control_operation_input_digest(scope, _KIND, version=5, private_approval=action)
        if not has_transition:
            locks.enter_context(ops.gateway_control_operation_transition(paths, operation_id))
            receipt = ops.read_gateway_control_operation(paths, operation_id, read_only=True)
        if receipt is None:
            receipt = ops._new_control_operation_receipt(scope, _KIND, _KIND, operation_id, digest, private_approval=action)
            receipt = replace(receipt, conversation_thread_id=payload['scope']['thread_id'])
            _require_delivered_approval(agent.conversation_store, agent.home_paths.root, receipt)
            write_json_file_atomic(ops.gateway_control_operation_path(paths, operation_id), receipt.to_dict())
        elif receipt.input_digest != digest:
            raise ops.GatewayControlOperationConflict('private approval input conflicts with original receipt')
    return private_approval_status(_submit_local(agent, paths, receipt))


def _submit_local(agent, paths, receipt):
    input_path = None
    with ops.gateway_control_operation_transition(paths, receipt.operation_id):
        current = ops.read_gateway_control_operation(paths, receipt.operation_id, read_only=True)
        if current != receipt:
            return current
        if receipt.state == 'prepared':
            current = replace(receipt, state='executing', updated_at=time.time())
            write_json_file_atomic(ops.gateway_control_operation_path(paths, receipt.operation_id), current.to_dict())
            try:
                input_path = _submit_approval_input(agent, current)
            except _ApprovalInputLockBusy:
                # 仍持原操作锁，保留首次点击及摘要，交由同一点击重试。
                write_json_file_atomic(ops.gateway_control_operation_path(paths, receipt.operation_id), receipt.to_dict())
                raise
            except BaseException as error:
                _settle_input_failure_locked(agent, paths, current, error)
                raise
        updated = reconcile_private_approval_locked(paths, current, agent=agent)
        if updated != current:
            write_json_file_atomic(ops.gateway_control_operation_path(paths, receipt.operation_id), updated.to_dict())
    if input_path is not None:
        wake_approval_path(input_path)
    return updated


def _submit_approval_input(agent, receipt):
    from ..common.json_io import locked_json_path, write_json_file_atomic_unlocked
    from ..conversation.agent_tool_approval import _transition_path
    from .private_interaction_service import validated_private_interaction_from_config
    action = require_private_approval_action(receipt.private_approval)
    body = {key: action[key] for key in ('reference', 'decision', 'message_id', 'chat_id')}
    _payload, locked = validated_private_interaction_from_config(
        agent.home_paths.root, agent.config, body, channel=receipt.channel, actor_id=receipt.user_id,
    )
    if locked is not None:
        raise ValueError('private approval user identity is unavailable')
    path, _scope, _request, _row = _permission_record(agent.conversation_store, agent.home_paths.root, receipt)
    with ExitStack() as locks:
        try:
            locks.enter_context(locked_json_path(_transition_path(path), blocking=False))
            locks.enter_context(locked_json_path(path, blocking=False))
        except BlockingIOError as error:
            raise _ApprovalInputLockBusy('原审批记录锁繁忙，输入尚未写入') from error
        _path, _scope, _request, row = _permission_record(agent.conversation_store, agent.home_paths.root, receipt)
        _require_delivered_approval(agent.conversation_store, agent.home_paths.root, receipt)
        expected = _decision_input(receipt)
        if row.get('decision_input') not in (None, expected):
            raise ops.GatewayControlOperationConflict('private approval already has different input')
        if row.get('decision_input') is None:
            write_json_file_atomic_unlocked(path, {**row, 'decision_input': expected})
    return path


# LLM: 此schema只引用原完整receipt，不含批准/用户角色/运行参数；摘要由原v5规范实现验证。
# 函数用途: 生成唯一决定输入的原回执锚点。
def _decision_input(receipt):
    return {'operation_id': receipt.operation_id, 'input_digest': receipt.input_digest}


# LLM: cancel参数仅用于已提交事实的过期MAC只读验证，不执行取消；原owner/scope/request/transport全部精确核对，不从JSON猜路径。
# 函数用途: 用原Store路径leaf读取同一签名审批记录，供提交、等待和只读对账共用。
def _permission_record(store, home_root, receipt):
    from ..common.json_io import read_json_object_report
    from ..conversation.agent_tool_approval import (
        _approval_request,
        _decision_from_payload,
        _record_matches,
        approval_path_for_store,
    )
    from ..conversation.tool_approval_scope import ToolApprovalScope
    from ..user_space.interaction_refs import verify_interaction_reference
    action = require_private_approval_action(receipt.private_approval)
    payload = verify_interaction_reference(home_root, action['reference'], channel=receipt.channel,
                                           actor_id=receipt.user_id, decision='cancel')
    if (payload.get('kind') != 'tool_approval' or OwnerIdentity(**payload['owner']) != ops._receipt_owner_identity(receipt)
            or payload['scope']['thread_id'] != receipt.conversation_id
            or payload['scope']['thread_id'] != receipt.conversation_thread_id):
        raise ValueError('private approval original identity changed')
    scope = ToolApprovalScope(**payload['scope'], agent_name='', active=False)
    path = approval_path_for_store(store, scope, payload['permission_id'])
    report = read_json_object_report(path, context='private.approval.original')
    row = report.payload
    if report.load_error is not None or not row:
        raise FileNotFoundError('private approval original record is unavailable')
    request = _approval_request(row.get('request'))
    transport = row.get('im_control') or {}
    if (not _record_matches(row, scope, request) or request.permission_id != payload['permission_id']
            or any(transport.get(key) != action[key] for key in ('reference', 'message_id', 'chat_id'))):
        raise ValueError('private approval original record changed')
    prior = _decision_from_payload(row)
    if (row.get('status') not in {'pending', 'decided'} or (row.get('status') == 'decided'
            and (prior is None or prior.permission_id != request.permission_id))):
        raise ValueError('private approval original decision is invalid')
    return path, scope, request, row


# LLM: 调用者持原op锁；完整同input决定才投影，UNKNOWN+waiter_retirement永不completed，旧用户决定/旧行不补origin。
# 函数用途: 将原waiter结果推进原回执，损坏或缺失证据保unknown。
def reconcile_private_approval_locked(paths, receipt, *, agent):
    from ..common.json_io import locked_json_path
    from ..conversation.agent_tool_approval import _decision_from_payload, _transition_path
    if receipt.state == 'completed' or receipt.state == 'prepared':
        return receipt
    try:
        if not _actual_approval_agent(agent, ops._receipt_owner_identity(receipt)):
            raise ValueError('private approval actual owner agent is unavailable')
        store, root = agent.conversation_store, agent.home_paths.root
        path, _scope, _request, row = _permission_record(store, root, receipt)
        with locked_json_path(_transition_path(path), blocking=False):
            _path, _scope, _request, row = _permission_record(store, root, receipt)
            if row.get('decision_input') != _decision_input(receipt):
                return receipt
            decision = _decision_from_payload(row)
            if decision is None or (receipt.state == 'terminal_unknown' and row.get('decision_origin') == 'waiter_retirement'):
                return receipt
            result = {'ok': decision.decision in {'approved', 'denied'} and not decision.reason_code, 'decision': decision.decision,
                      'run_id': row['run_id'], 'permission_id': decision.permission_id,
                      **({'reason_code': decision.reason_code} if decision.reason_code else {}),
                      **({'clicked_by': row['decision_by']} if row.get('decision_by') else {}),
                      **({'error_code': row['decision_input_error_code']} if row.get('decision_input_error_code') else {})}
            return replace(receipt, state='completed', result=_decision_result(result).to_dict(), error={}, updated_at=time.time())
    except BlockingIOError:
        return receipt
    except (FileNotFoundError, ValueError) as error:
        return replace(receipt, state='terminal_unknown', error=runtime_error_report(error, context='private.approval.observe'), updated_at=time.time())


# LLM: 原publish同线程局部callback不是权限；实际scope/端口仍逐次核验，wait退出即关闭，不执行旧Context/复制Params。
# 函数用途: 保存原waiter应用输入的本地回调和唯一退出开关，不建立全局句柄表。
def approval_input_callbacks(agent, handle):
    import os
    import threading

    from .paths import gateway_paths, gateway_paths_from_root
    from .request_binding import GatewayTaskBindingWriter
    writer = getattr(getattr(agent, '_current_run_params', None), 'conversation_task_binding_callback', None)
    if isinstance(writer, GatewayTaskBindingWriter):
        paths = gateway_paths_from_root(writer.request_path.parent.parent.parent)
    else:
        paths = gateway_paths(agent)
    pid, thread, active = os.getpid(), threading.get_ident(), [True]

    # LLM: callback仅在原等待线程活寿命内批准消费；纯退休已分离，不受op锁忙阻塞或借本callback恢复执行权。
    # 函数用途: 让实际调用线程核验并应用自己的那一条用户输入。
    def consume():
        if not active[0] or pid != os.getpid() or thread != threading.get_ident():
            raise ValueError('private approval original waiter is unavailable')
        from ..common.json_io import read_json_object_report
        row = read_json_object_report(handle.path, context='private.approval.input').payload
        raw = row.get('decision_input')
        if raw is None:
            return None
        if not isinstance(raw, dict) or set(raw) != {'operation_id', 'input_digest'}:
            raise ValueError('private approval decision input is invalid')
        return _consume_input_locked(agent, handle, paths, raw)

    # LLM: 只关闭这次原handle局部callback，不能清账、释放claim或让后来的waiter重新授权旧input。
    # 函数用途: 在原wait finally使迟到调用失效。
    def close():
        active[0] = False
    return consume, close


# LLM: 批准仍原执行短门→op→permission，unknown先赢不应用，已决定先赢只读；此入口不再承担纯退休写入。
# 函数用途: 仅原等待线程在所有实际权限门通过后处理同一个输入。
def _consume_input_locked(agent, handle, paths, raw):
    from ..common.json_io import locked_json_path
    from ..conversation.agent_tool_approval import (
        _decision_from_payload,
        _record_matches,
        _transition_path,
    )
    with ops.try_gateway_control_operation_transition(paths, raw['operation_id']) as acquired:
        if not acquired:
            return None
        receipt = ops.read_gateway_control_operation(paths, raw['operation_id'], read_only=True)
        if receipt is None or receipt.private_approval is None or raw != _decision_input(receipt):
            raise ValueError('private approval original receipt changed')
        with ExitStack() as locks:
            try:
                locks.enter_context(locked_json_path(_transition_path(handle.path), blocking=False))
            except BlockingIOError:
                return None
            path, scope, request, row = _permission_record(agent.conversation_store, agent.home_paths.root, receipt)
            if path != handle.path or not _record_matches(row, handle.scope, handle.request) or row.get('decision_input') != raw:
                raise ValueError('private approval waiter identity changed')
            prior = _decision_from_payload(row)
            if prior is not None:
                return prior
            if receipt.state != 'executing':
                return ToolApprovalDecision(request.permission_id, 'unavailable', reason_code='APPROVAL_UNAVAILABLE')
            return _apply_input_locked(agent, handle, receipt, scope, request)


# LLM: 持原op/permission且原scope/期限已由wait复核；当前密码/admin/MAC再次核验，失败原位unavailable，不等待解锁后应用旧点击。
# 函数用途: 复用唯一审批inner写决定和审计，不从JSON创建当前writer/claim/attempt。
def _apply_input_locked(agent, handle, receipt, scope, request):
    from ..common.json_io import read_json_object_report
    from ..common.json_io import write_json_file_atomic as write_row
    from ..conversation.agent_tool_approval import _resolve_agent_tool_approval_locked
    from .private_interaction_service import validated_private_interaction_from_config
    body = {key: receipt.private_approval[key] for key in ('reference', 'decision', 'message_id', 'chat_id')}
    try:
        payload, locked = validated_private_interaction_from_config(agent.home_paths.root, agent.config, body,
            channel=receipt.channel, actor_id=receipt.user_id)
    except ValueError:
        payload, locked = None, {'error_code': 'IM_INTERACTION_INVALID'}
    if locked is not None:
        decision = ToolApprovalDecision(request.permission_id, 'unavailable', reason_code='APPROVAL_UNAVAILABLE')
        row = read_json_object_report(handle.path, context='private.approval.retire').payload
        write_row(handle.path, {**row, 'status': 'decided', 'decision': decision.to_dict(),
                                'decision_input_error_code': str(locked['error_code'])}, blocking=False)
        return decision
    decision = ToolApprovalDecision(request.permission_id, body['decision'])
    _resolve_agent_tool_approval_locked(agent, handle.path, handle.scope, request, decision,
                                       interaction_actor=payload, blocking=False)
    return decision


# LLM: 原业务结果仅作同receipt安全投影；不携工具参数、私密表单或MAC，成功只认原决定器已提交结果。
# 函数用途: 将原批准/拒绝结果封到同一个控制终态。
def _decision_result(result):
    return ConversationControlResult(_KIND, bool(result['ok']),
        str(result.get('message') or ('已处理原审批决定。' if result['ok'] else '原审批决定未生效。')), details=result)


# LLM: queued/executing与unknown均不是批准；只重放原completed.details，不主动执行、重排、修账或清P3。
# 函数用途: 给原私卡回调返回准确受理状态，保留卡片直到执行者确认。
def private_approval_status(receipt):
    if receipt.state == 'completed':
        return dict(receipt.result['details'])
    if receipt.state == 'terminal_unknown':
        return {'ok': False, 'status': 'unknown', 'operation_id': receipt.operation_id,
                'decision': 'pending', 'error_code': 'CONTROL_OPERATION_DELIVERY_UNKNOWN',
                'message': '原审批点击的结果尚未确认；系统不会重复批准，请查询原任务状态。'}
    return {'ok': True, 'status': 'queued', 'operation_id': receipt.operation_id, 'decision': 'pending',
            'message': '审批点击已受理，仍待原执行者核验；尚未批准或拒绝本次调用。'}


# LLM: 新输入仍守原已发送私人卡及绝对截止；只读对账不调用本门，以免过期抹掉已记录决定。
# 函数用途: 在首次prepare或提交输入前拒绝错卡、未送达或过期的原审批。
def _require_delivered_approval(store, home_root, receipt):
    from ..conversation.im_tool_approval import im_approval_wait_live
    try:
        _path, _scope, _request, row = _permission_record(store, home_root, receipt)
    except FileNotFoundError as error:
        raise ValueError('private approval original card is unavailable') from error
    if not im_approval_wait_live(row, time.time()):
        raise ValueError('private approval original card is unavailable')


def _settle_input_failure_locked(agent, paths, receipt, error):
    try:
        updated = reconcile_private_approval_locked(paths, receipt, agent=agent)
        if updated.state != 'completed':
            updated = replace(receipt, state='terminal_unknown', updated_at=time.time(),
                error=runtime_error_report(error, context='private.approval.input'))
        write_json_file_atomic(ops.gateway_control_operation_path(paths, receipt.operation_id), updated.to_dict())
    except BaseException:
        error.add_note('private_approval_settlement_unconfirmed')
        raise error from None
