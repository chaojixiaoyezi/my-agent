"""从测试写入的全体请求构造排序样本，包含未到期的恢复项。"""

from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.request_worker import (
    _pending_request_entry_sort_key,
    _PendingGatewayRequest,
)


def pending_samples(paths):
    entries = (_PendingGatewayRequest(path, read_json_file(path)) for path in paths.inbox.glob("*.json"))
    return sorted(entries, key=_pending_request_entry_sort_key)


def pending_paths(paths):
    return [entry.path for entry in pending_samples(paths)]
