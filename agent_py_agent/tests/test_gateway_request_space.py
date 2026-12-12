"""旧受理空间快照只由宿主写入；客户端输入不能自带这份快照。"""
import pytest

from agent_py_agent.agent.gateway_parts.request_space import REQUEST_SPACE_KEY


def test_http_input_cannot_supply_host_snapshot():
    from agent_py_agent.agent.gateway_parts.http_handlers import _prepare_http_gateway_input
    with pytest.raises(ValueError, match="客户端"):
        _prepare_http_gateway_input(None, None, {REQUEST_SPACE_KEY: {"space_id": "forged"}})
