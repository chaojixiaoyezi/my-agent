"""识别原审批运输未结，保留同一个异常对象。"""

def is_private_approval_transport_error(error):
    from ..backends.bounded_call import BoundedCallExitUnconfirmedError
    from ..common.owner_write_errors import ToolWriteContextUnavailable
    from .agent_tool_approval import ApprovalRetirementUnconfirmedError
    return isinstance(error, (BoundedCallExitUnconfirmedError, ToolWriteContextUnavailable,
                              ApprovalRetirementUnconfirmedError))

# LLM: 只认真实类型，普通同码异常不升级；同一未结对象必须交原请求/P3出口，不当unavailable退休。
# 函数用途: 在旧best-effort边界优先穿透实际运输异常。
def raise_private_approval_transport_error(error):
    if is_private_approval_transport_error(error):
        raise error
