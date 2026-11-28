"""单进程 HTTP 在边界保留具体未确认错误，控制中断原样传播。"""
import pytest

from agent_py_agent.agent.backends.bounded_call import BoundedCallExitUnconfirmedError
from agent_py_agent.agent.gateway_parts import control_service, http_handlers
from agent_py_agent.tests.test_conveyor_m21_turn_stop import _post
from agent_py_agent.tests.test_conveyor_m21_turn_stop import gateway as gateway


class _UnconfirmedArgument(BoundedCallExitUnconfirmedError, ValueError):
    pass


def test_typed_failure_precedes_invalid_argument_at_the_http_boundary(gateway, monkeypatch):
    error = _UnconfirmedArgument("original-call", "worker_exit_unconfirmed")
    def fail(*args):
        raise error
    monkeypatch.setattr(control_service, "execute_client_turn_stop", fail)
    receipts = gateway[1].root / "control_operations"
    before = set(receipts.glob("*.json"))
    code, payload = _post(gateway, "/client/turn-stop", {"message_id": "original-call"})
    assert code == 500 and payload["error_code"] == error.error_code
    assert set(receipts.glob("*.json")) == before


def test_stop_boundary_does_not_reclassify_keyboard_interrupt(monkeypatch):
    from types import SimpleNamespace

    error = KeyboardInterrupt()
    def interrupted():
        raise error
    monkeypatch.setattr(http_handlers, "require_trusted_source", lambda _handler: False)
    handler = SimpleNamespace(_read_json=interrupted, _send_json=lambda *_: pytest.fail("unexpected response"))
    with pytest.raises(KeyboardInterrupt) as raised:
        http_handlers.handle_client_turn_stop(handler, object())
    assert raised.value is error
