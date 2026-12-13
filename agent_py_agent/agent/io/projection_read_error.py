"""只读投影与错误分类器共享的异常类型，不依赖运行库或连接池。"""


class ProjectionReadUnavailableError(OSError):
    """现存投影无法只读核实；调用方保留未知，按结构化原因决定是否延期。"""

    error_code = "PROJECTION_READ_UNAVAILABLE"
    effect_scope = "projection_read"

    def __init__(self, message, *, reason="unverified_read", retryable=False, effect_outcome="unknown",
                 database=None, operation=None, sqlite_errorcode=None, sqlite_errorname=None):
        super().__init__(message)
        self.reason = reason
        self.retryable = retryable
        self.effect_outcome = effect_outcome
        self.database = database
        self.operation = operation
        self.sqlite_errorcode = sqlite_errorcode
        self.sqlite_errorname = sqlite_errorname
