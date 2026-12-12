"""宿主写操作跨层共享的派发拒绝、后台提交拒绝与创建锁争用类型。"""


class ToolWriteContextUnavailable(RuntimeError):
    """工具缺少原领取上下文，或原操作不允许继续投递。"""

    error_code = "GLOBAL_WRITE_REJECTED"


class SubagentCreationGuardBusy(BlockingIOError):
    """首次尝试创建锁发生竞争，调用方可在释放外层短锁后重试。"""


class BackgroundCommitRefused(RuntimeError):
    """当前代已停止接纳提交，调用方保留原续作位置。"""

    def __init__(self, owner: str, watermark: object = None):
        self.owner = owner
        self.watermark = watermark
        RuntimeError.__init__(self, "后台提交未执行：本代正在排空，请由接班进程按原续点继续。")
