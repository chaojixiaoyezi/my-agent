"""宿主写操作跨层共享的派发拒绝与创建锁争用类型。"""


class ToolWriteContextUnavailable(RuntimeError):
    """工具缺少原领取上下文，或原操作不允许继续投递。"""

    error_code = "GLOBAL_WRITE_REJECTED"


class SubagentCreationGuardBusy(BlockingIOError):
    """首次尝试创建锁发生竞争，调用方可在释放外层短锁后重试。"""
