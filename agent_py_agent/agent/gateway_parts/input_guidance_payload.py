"""从受理回执重建普通用户输入的通道范围。"""
from dataclasses import replace

from .control_service import GatewayControlScope
from .request_owner_binding import frozen_request_owner


# LLM: 只从同一完整prepared恢复原peer和typed owner，metadata不能自证当前权限；用于同口径纯比较，不创建线程或Agent。
# 函数用途: 给固定guidance与目标核验共用一份输入scope。
def input_scope(receipt):
    prepared, metadata = receipt.prepared_request, dict(receipt.prepared_request.get('metadata') or {})
    conversation = prepared.get('conversation') or {}
    metadata.update(message_id=receipt.client_message_id, gateway_input_request_id=receipt.request_id)
    scope = GatewayControlScope(user_id=prepared['user_id'], channel=metadata['channel'],
        conversation_id=str(conversation.get('channel_conversation_id') or conversation.get('id') or ''),
        metadata=metadata, input_media=tuple(prepared.get('input_media') or ()))
    scope = replace(scope, resolved_owner=frozen_request_owner(prepared))
    return scope
