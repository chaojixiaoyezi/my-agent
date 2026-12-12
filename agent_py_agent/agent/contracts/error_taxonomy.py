"""保留现有错误分类导入入口，登记与查询由 errors 包提供。"""

from .errors import (
    ERROR_CONTRACTS,
    ErrorCode,
    ErrorContract,
    classify_error,
    error_contract,
    tool_failure_taxonomy,
)

__all__ = [
    "ERROR_CONTRACTS",
    "ErrorCode",
    "ErrorContract",
    "classify_error",
    "error_contract",
    "tool_failure_taxonomy",
]
