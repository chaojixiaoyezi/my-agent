import urllib.error
import urllib.request

import pytest
from test_gateway_auth_hardening import _TOKEN, _auth_mw, _host, _Paths

from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.local_storage.shadow_rebuild import _journal
from agent_py_agent.agent.local_storage.store import LocalStore
from agent_py_agent.agent.user_space.storage_migration import (
    foreground_activity,
    idle_foreground_window,
)


def test_foreground_arrival_permanently_revokes_existing_idle_window():
    previous = idle_foreground_window()
    assert previous is not None and previous()
    with foreground_activity():
        assert idle_foreground_window() is None
        assert not previous()
    assert not previous()
    current = idle_foreground_window()
    assert current is not None and current()


def test_gateway_idle_window_counts_authenticated_business_and_preserves_public_polls(tmp_path):
    server = GatewayHTTPServer(0, _Paths(tmp_path), params=GatewayHTTPServerParams(
        agent=_host(tmp_path), auth_middleware=_auth_mw(),
    ))
    server.start()
    try:
        port = server.server.server_address[1]

        def status(path, *, token=None, data=None):
            request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data)
            if token is not None:
                request.add_header("X-Gateway-Token", token)
            try:
                with urllib.request.urlopen(request, timeout=5) as response:
                    response.read()
                    return response.status
            except urllib.error.HTTPError as error:
                with error:
                    error.read()
                    return error.code

        previous = idle_foreground_window()
        assert previous is not None and previous()
        assert status("/status") == 200
        assert status("/metrics") == 200
        assert status("/control", data=b"{}") == 403
        assert status("/unsupported", token=_TOKEN) == 404
        assert previous()
        status("/control", token=_TOKEN, data=b"{}")
        assert not previous()
    finally:
        server.stop()


def test_local_store_does_not_birth_empty_db_over_invalid_shadow_journal(tmp_path):
    database = tmp_path / "local.db"
    journal = _journal(database)
    journal.write_text("{invalid", encoding="utf-8")
    with pytest.raises(ValueError):
        LocalStore(database)
    assert not database.exists()
    assert journal.read_text(encoding="utf-8") == "{invalid"
