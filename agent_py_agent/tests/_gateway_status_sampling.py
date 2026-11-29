"""原组件采集单测的采样接缝；真实 HTTP 生命周期和限时读另用回环测量。"""
import json
import time
from contextlib import contextmanager
from types import SimpleNamespace

from agent_py_agent.agent.gateway_parts.http_handlers import (
    _STATUS_COUNTS_REFRESH_SECONDS,
    collect_gateway_status,
    handle_status,
)
from agent_py_agent.agent.gateway_parts.status_publication import GatewayStatusPublisher


def _read(handler, server, publisher):
    transport = SimpleNamespace(
        headers=getattr(handler, "headers", {}), client_address=getattr(handler, "client_address", None),
        _send_payload=lambda code, content_type, payload: handler._send_json(code, json.loads(payload)),
    )
    service = SimpleNamespace(auth_middleware=getattr(server, "auth_middleware", None), status_publisher=publisher)
    handle_status(transport, service)


def sample_status_once(handler, server):
    """冻结组件单测指定的那次源状态，仍经正式的公共/可信分流和 JSON 字节编码。"""
    publisher = GatewayStatusPublisher(lambda: collect_gateway_status(server), 60)
    publisher._refresh_once()
    _read(handler, server, publisher)


@contextmanager
def running_status_reader(handler, server):
    publisher = GatewayStatusPublisher(
        lambda: collect_gateway_status(server, watch_counts=publisher.watch_refresh),
        _STATUS_COUNTS_REFRESH_SECONDS,
    )
    publisher.start()
    try:
        yield publisher.request_refresh, lambda: _read(handler, server, publisher)
    finally:
        publisher.stop()
        publisher.join(5)
        assert not publisher._thread.is_alive()


def wait_status_wire(read, predicate, publisher, deadline=5):
    """真实写入后的第一张异步快照由原发布者生成，轮询者只读原 HTTP。"""
    until = time.monotonic() + deadline
    publisher.request_refresh()
    while True:
        result = read()
        if predicate(result):
            return result
        if time.monotonic() >= until:
            raise AssertionError(f"指定状态未发布，末次观测为 {result!r}")
        time.sleep(0.01)
