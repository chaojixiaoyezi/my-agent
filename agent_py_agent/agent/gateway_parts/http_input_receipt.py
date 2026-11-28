"""HTTP 工作区投影与已冻结业务输入的幂等排队。"""

from . import input_delivery_service as inputs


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


def accept_prepared_queued_http_input(server, preparation: inputs.GatewayInputPreparation) -> inputs.GatewayInputReceipt:
    """受信业务调用已冻结 owner/线程/执行来源；只复用原完整回执及队列提交。"""
    from .request_owner_binding import frozen_request_owner

    if preparation.prepare_request is not None or frozen_request_owner(preparation.prepared_request) is None:
        raise ValueError("prepared business input requires frozen owner and queue-only delivery")
    with inputs.gateway_input_transition(server.paths, preparation.request_id):
        receipt, created = inputs.load_or_prepare_gateway_input_request_locked(server.paths, preparation)
        if receipt.state == "pending" and not receipt.target_turn_id:
            receipt, _ = inputs.queue_gateway_input_locked(server.paths, receipt)
    if created and receipt.state == "queued":
        from .event_points import prompt_queued

        prompt_queued(server, receipt.prepared_request)
    if receipt.state == "queued":
        from .conversation_status_view import note_accepted_conversation_status_input

        note_accepted_conversation_status_input(server, receipt.prepared_request)
    return receipt
