# LLM: 此叶子只在主HTTP认证/摘要/actor/media构造之后接原C实际work；receipt-first不重签，未知不下放foreign Agent，不把运输投影当业务权。
# 模块用途: 冷/健康C受理原输入，内层typed仅在HTTP边界固定503等待；Count0原入口和权限不变。
from dataclasses import dataclass

from ..common.fast_dataclass import fast_frozen
from . import input_delivery_service as inputs
from .control_plane import server_wait_projection
from .im_dispatch_policy import IM_DISPATCH_KEY
from .io import GatewayLockDeadlineExpired
from .multiprocess_input_receipt import CoordinatorInputReceiptSource
from .workspace_scope import GatewayWorkspaceScopeError


# LLM: 仅汇集原HTTP已鉴权/摘要/actor/media输入；不是授权对象，所有写仍经过原actual-work source与最后门。
# 类用途: 将原handler这次完整受理参数一起交给C叶子，避免多份位置参数相互错配。
@fast_frozen
@dataclass(frozen=True, slots=True)
class CoordinatorInputRequest:
    prepared_request: dict
    scope: object
    request_id: str
    client_input_digest: str
    client_message_id: str
    guidance_key: str
    allow_active_turn: bool


def gateway_http_workspace_projection(prepared: dict) -> dict[str, object]:
    from .workspace_scope import GATEWAY_WORKSPACE_RECEIPT_KEY

    record = prepared.get(GATEWAY_WORKSPACE_RECEIPT_KEY)
    if not isinstance(record, dict):
        return {}
    path = record.get("workspace_path")
    roots = record.get("workspace_roots")
    if not isinstance(path, str) or not isinstance(roots, list) or not all(isinstance(root, str) for root in roots):
        return {}
    return {"workspace_path": path, "workspace_roots": roots}


def gateway_http_input_status_payload(receipt: inputs.GatewayInputReceipt) -> dict[str, object]:
    return {**inputs.gateway_input_status_payload(receipt), **gateway_http_workspace_projection(receipt.prepared_request)}


def accept_prepared_queued_http_input(handler, server, request: CoordinatorInputRequest) -> inputs.GatewayInputReceipt:
    """受信业务调用已冻结 owner/线程/执行来源；只复用原完整回执及队列提交。"""
    from .request_owner_binding import frozen_request_owner

    prepared = request.prepared_request
    if request.allow_active_turn or frozen_request_owner(prepared) is None:
        raise ValueError("prepared business input requires frozen owner and queue-only delivery")
    preparation = inputs.GatewayInputPreparation(
        request_id=request.request_id, client_input_digest=request.client_input_digest,
        client_message_id=request.client_message_id, guidance_dedupe_key=request.guidance_key,
        prepared_request=prepared, prepare_request=None,
    )
    if getattr(server, "control_plane", None) is not None or getattr(server, "drain_runtime", None) is not None:
        source = CoordinatorInputReceiptSource(handler, server)
        receipt, created = source.prepare(preparation)
        if receipt.state == "pending" and not receipt.target_turn_id and receipt.transport is None:
            receipt = source.queue_unbound(receipt)
        source.require_original()
    else:
        with inputs.gateway_input_transition(server.paths, request.request_id):
            receipt, created = inputs.load_or_prepare_gateway_input_request_locked(server.paths, preparation)
            if receipt.state == "pending" and not receipt.target_turn_id and receipt.transport is None:
                receipt, _ = inputs.queue_gateway_input_locked(server.paths, receipt)
    if created and receipt.state == "queued":
        from .event_points import prompt_queued

        prompt_queued(server, receipt.prepared_request)
    if receipt.state == "queued":
        from .conversation_status_view import note_accepted_conversation_status_input

        note_accepted_conversation_status_input(server, receipt.prepared_request)
    return receipt


# LLM: 只调用固定C三动作；existing只重放原身份，fresh由真实创建链决定，quarantine/delegated完整排队，未决运输不能再选新目标。
# 函数用途: 在这次实际HTTP工作片内保存输入并返回原结构化去向，不运行业务Agent。
def _handle_coordinator_input(handler, server, request):
    from .http_handlers import _prepare_http_gateway_input

    prepared_request, scope, request_id = request.prepared_request, request.scope, request.request_id
    client_input_digest, client_message_id = request.client_input_digest, request.client_message_id
    guidance_key, allow_active_turn = request.guidance_key, request.allow_active_turn
    source = CoordinatorInputReceiptSource(handler, server)
    receipt, created = source.prepare(inputs.GatewayInputPreparation(request_id=request_id, client_input_digest=client_input_digest,
        client_message_id=client_message_id, guidance_dedupe_key=guidance_key, prepared_request=prepared_request,
        prepare_request=lambda prepared: _prepare_http_gateway_input(server, scope, prepared)))
    wait = server_wait_projection(server, receipt.prepared_request) if receipt.state != 'consumed' else {}
    delegated = (receipt.prepared_request.get(IM_DISPATCH_KEY) or {}).get('mode') == 'delegated'
    if created:
        receipt = source.route_fresh(receipt, scope, allow_active=allow_active_turn and not wait and not delegated)
    elif receipt.state == 'queued':
        receipt = source.queue_unbound(receipt)
    elif receipt.transport is not None:
        receipt = source.bind_original_guidance(receipt)
    if wait:
        from .wait_acceptance import confirm_wait_acceptance

        receipt = confirm_wait_acceptance(server.paths, request_id, wait, receipt=receipt)
        if receipt.state == 'consumed':
            wait = {}
    if created and receipt.state == 'queued' and not wait:
        from .event_points import prompt_queued

        prompt_queued(server, receipt.prepared_request)
    source.require_original()
    if receipt.state == 'queued':
        from .conversation_status_view import note_accepted_conversation_status_input

        note_accepted_conversation_status_input(server, receipt.prepared_request)
    handler._send_json(202, {**gateway_http_input_status_payload(receipt), **wait})


# LLM: 原CoordinatorInputRequest仅聚合已鉴权字段；内层actual typed同对象到本次HTTP最外边界才投影固定503，不写终态/ACK/许可，KeyboardInterrupt/SystemExit不吞。
# 函数用途: 把本次C收件未确认事实安全返给原request_id；不将部分提交说成未执行/已接受/普通失败。
def handle_coordinator_input(handler, server, request: CoordinatorInputRequest):
    from ..runtime_errors import DataCorruptionError
    from .multiprocess_global_write import GlobalWriteError
    from .multiprocess_input_reconcile import _UNCERTAIN

    request_id = request.request_id
    try:
        return _handle_coordinator_input(handler, server, request)
    except (KeyboardInterrupt, SystemExit, GatewayLockDeadlineExpired):
        raise
    except (*_UNCERTAIN, GlobalWriteError) as error:
        handler._send_json(503, {'error': 'input acceptance durability is unconfirmed',
            'error_code': str(getattr(error, 'error_code', '') or type(error).__name__),
            'request_id': request_id, 'terminal': False, 'status': 'waiting'})
    except DataCorruptionError:
        handler._send_json(503, {'error': 'gateway input receipt is temporarily unavailable',
            'error_code': 'DataCorruptionError', 'request_id': request_id, 'terminal': False})
    except GatewayWorkspaceScopeError as error:
        handler._send_json(400, {'ok': False, 'error_code': error.error_code,
            'request_id': request_id, 'effect_outcome': 'not_started', 'message': str(error)})
    except ValueError:
        handler._send_json(409, {'error': 'gateway input identity conflicts',
            'error_code': 'IDEMPOTENCY_CONFLICT', 'request_id': request_id, 'terminal': False})
    except OSError as error:
        handler._send_json(503, {'error': 'input acceptance durability is unconfirmed',
            'error_code': type(error).__name__, 'request_id': request_id, 'terminal': False})
