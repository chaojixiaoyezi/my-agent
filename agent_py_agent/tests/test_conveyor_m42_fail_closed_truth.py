from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter.feishu_agent_panel import _check_session_lock


@pytest.mark.parametrize("mode", ["missing", "service_error", "decision_error"])
def test_panel_lock_unavailable_denies_action(mode, monkeypatch):
    from agent_py_agent.agent.user_space import session_admission as admission

    def unavailable(*args, **kwargs):
        raise OSError("simulated I/O error")

    adapter = SimpleNamespace(_session_lock_enabled=True)
    if mode == "service_error":
        adapter._unlock = SimpleNamespace(status=unavailable)
    if mode == "decision_error":
        adapter._unlock = object()
        monkeypatch.setattr(admission, "check_session_admission", unavailable)
    denial = _check_session_lock(adapter, "actor")
    assert denial is not None
    assert denial["error_code"] == "FEISHU_PANEL_LOCK_UNAVAILABLE"
    assert denial["retryable"] is True
    assert _check_session_lock(SimpleNamespace(_session_lock_enabled=False), "actor") is None


@pytest.mark.parametrize("mode", ["allowed", "unlock", "set"])
def test_panel_uses_the_existing_dm_decision(mode):
    cards = []
    adapter = SimpleNamespace(
        _login_username_policy="optional",
        _unlock=SimpleNamespace(
            status=lambda actor, *, is_group: SimpleNamespace(
                locked=mode == "unlock", requires_password_setup=mode == "set",
            ),
        ),
        _send_password_card=lambda actor, action: cards.append((actor, action)),
    )
    decision = _check_session_lock(adapter, "actor")
    if mode == "allowed":
        assert decision is None and cards == []
    else:
        assert decision["toast"]["type"] == "warning" and cards == [("actor", mode)]


def test_new_error_codes_have_expected_retry_policy():
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract

    for code, retryable in (
        ("FEISHU_PANEL_LOCK_UNAVAILABLE", True),
    ):
        contract = error_contract(code)
        assert contract.code == code and contract.retryable is retryable
