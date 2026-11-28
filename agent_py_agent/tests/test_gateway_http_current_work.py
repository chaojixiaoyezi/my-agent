"""实际 HTTP 池线程按原始异常分流并释放连接。"""
import threading
import time

import pytest

from agent_py_agent.agent.gateway_parts.bounded_http_server import (
    GatewayBoundedHTTPServer,
    HTTPServer,
)


@pytest.mark.parametrize("failure", [None, RuntimeError("handler failed"), BaseException("handler exited")])
def test_http_worker_preserves_exception_identity_and_closes_connection(failure):
    server = GatewayBoundedHTTPServer(("127.0.0.1", 0), object, bind_and_activate=False)
    request, address = object(), ("127.0.0.1", 1)
    seen = []

    def finish(original, client):
        assert original is request and client == address
        assert threading.current_thread() is not threading.main_thread()
        seen.append("finish")
        if failure is not None:
            raise failure

    server.finish_request = finish
    server.handle_error = lambda *_args: seen.append("error")
    server.shutdown_request = lambda original: seen.append(("closed", original))
    with server, server._request_executor as pool:
        result = pool.submit(server._process_request_worker, request, address, time.monotonic())
        if failure is not None and not isinstance(failure, Exception):
            with pytest.raises(BaseException) as caught:
                result.result(timeout=3)
            assert caught.value is failure
        else:
            result.result(timeout=3)
    assert seen == ["finish", *(["error"] if isinstance(failure, Exception) else []), ("closed", request)]
