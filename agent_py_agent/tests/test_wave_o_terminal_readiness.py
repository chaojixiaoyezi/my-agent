from __future__ import annotations

import errno
import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.gateway_parts import io, owner_retention, response_renderer
from agent_py_agent.agent.gateway_parts.durable_commit import (
    TERMINAL_COMMIT_TOKEN,
    terminal_confirmation_path,
)

from agent_py_agent.agent.user_space import kept_files

_REQUEST_ID = "terminal-readiness"
_RESPONSE = {"id": _REQUEST_ID, "ok": True, "status": "done", "response": "已完成"}
KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield


@pytest.fixture(params=["local/main", "providers/feishu/users/ou_readiness"], ids=["local", "feishu"])
def terminal_path(tmp_path, request):
    return tmp_path / "owners" / request.param / "gateway" / "requests" / "terminal" / f"{_REQUEST_ID}.json"


def _envelope():
    return {
        "schema_version": "gateway_terminal_request.v1",
        "id": _REQUEST_ID,
        "terminal_response": _RESPONSE,
    }


@pytest.mark.parametrize("failure", [BlockingIOError(errno.EBUSY, "index busy"), OSError(errno.ETIMEDOUT, "timeout")])
def test_sealed_poll_waits_for_recoverable_index_failure(terminal_path, monkeypatch, failure):
    root = terminal_path.parents[2]
    attempts = 0

    def lookup(paths, relative, *, no_repair, deadline):
        nonlocal attempts
        assert paths.root == root
        assert relative == terminal_path.relative_to(root).as_posix()
        assert no_repair
        attempts += 1
        if attempts <= 2:
            raise failure
        return json.dumps(_envelope()).encode()

    monkeypatch.setattr(owner_retention, "lookup_sealed_receipt", lookup)
    state = response_renderer.GatewayResponsePollState()
    assert response_renderer.read_gateway_terminal_response_file_when_ready(terminal_path, state=state) == {}
    direct = response_renderer.read_gateway_terminal_response_file(terminal_path, include_sealed=True)
    assert direct["error_code"] == "GATEWAY_RESPONSE_LOAD_ERROR"
    assert response_renderer.read_gateway_terminal_response_file_when_ready(terminal_path, state=state) == _RESPONSE
    assert attempts == 3


@pytest.mark.parametrize("sealed", [False, True], ids=["loose", "sealed"])
def test_poll_still_reports_corrupt_terminal(terminal_path, monkeypatch, sealed):
    corrupted = b'{"id":'
    if sealed:
        monkeypatch.setattr(owner_retention, "lookup_sealed_receipt", lambda *_args, **_kwargs: corrupted)
    else:
        terminal_path.parent.mkdir(parents=True)
        terminal_path.write_bytes(corrupted)
    state = response_renderer.GatewayResponsePollState()
    response = response_renderer.read_gateway_terminal_response_file_when_ready(terminal_path, state=state)
    assert response["error_code"] == "GATEWAY_RESPONSE_LOAD_ERROR"
    assert response["ok"] is False


def test_loose_terminal_retries_transient_read_with_unchanged_stat(terminal_path, monkeypatch):
    terminal_path.parent.mkdir(parents=True)
    terminal_path.write_text(json.dumps(_envelope()))
    real_read = io.read_bytes_beneath
    original_signature = cache_freshness.cache_stat_signature(terminal_path.stat())
    now = terminal_path.stat().st_mtime + cache_freshness.CACHE_TRUST_AGE_SECONDS + 1
    monkeypatch.setattr(cache_freshness, "time", SimpleNamespace(time=lambda: now))

    def unavailable(*_args, **_kwargs):
        raise OSError(errno.EIO, "temporary read failure")

    monkeypatch.setattr(io, "read_bytes_beneath", unavailable)
    state = response_renderer.GatewayResponsePollState()
    assert response_renderer.read_gateway_terminal_response_file_when_ready(terminal_path, state=state) == {}
    monkeypatch.setattr(io, "read_bytes_beneath", real_read)
    assert cache_freshness.cache_stat_signature(terminal_path.stat()) == original_signature
    assert response_renderer.read_gateway_terminal_response_file_when_ready(terminal_path, state=state) == _RESPONSE


def test_loose_terminal_waits_for_confirmation_past_stat_trust_window(terminal_path, monkeypatch):
    token = "a" * 32
    terminal_path.parent.mkdir(parents=True)
    terminal_path.write_text(json.dumps({**_envelope(), TERMINAL_COMMIT_TOKEN: token}))
    stat = terminal_path.stat()
    original_signature = cache_freshness.cache_stat_signature(stat)
    now = stat.st_mtime
    monkeypatch.setattr(cache_freshness, "time", SimpleNamespace(time=lambda: now))

    state = response_renderer.GatewayResponsePollState()
    assert not cache_freshness.cache_entry_trustworthy(stat.st_mtime_ns)
    assert response_renderer.read_gateway_terminal_response_file_when_ready(terminal_path, state=state) == {}
    now += cache_freshness.CACHE_TRUST_AGE_SECONDS + 1
    assert cache_freshness.cache_entry_trustworthy(stat.st_mtime_ns)
    assert response_renderer.read_gateway_terminal_response_file_when_ready(terminal_path, state=state) == {}

    confirmation = terminal_confirmation_path(terminal_path)
    confirmation.parent.mkdir(parents=True)
    confirmation.write_text(json.dumps({TERMINAL_COMMIT_TOKEN: token}))
    assert cache_freshness.cache_stat_signature(terminal_path.stat()) == original_signature
    assert response_renderer.read_gateway_terminal_response_file_when_ready(terminal_path, state=state) == _RESPONSE
    assert response_renderer.read_gateway_terminal_response_file_when_ready(terminal_path, state=state) == {}
