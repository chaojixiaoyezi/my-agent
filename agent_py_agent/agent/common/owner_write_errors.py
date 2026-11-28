"""工具执行路径和调用方共用的原操作派发拒绝类型。"""


class ToolWriteContextUnavailable(RuntimeError):
    """工具缺少原领取上下文，或原操作不允许继续投递。"""

    error_code = "GLOBAL_WRITE_REJECTED"
