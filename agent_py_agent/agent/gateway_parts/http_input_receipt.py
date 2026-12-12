"""HTTP 工作区投影与输入回执。"""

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
