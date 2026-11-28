"""单进程首次输入固定原始载荷和 owner。"""
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts.io import (
    GATEWAY_REQUEST_FINGERPRINT_SCHEMA,
    gateway_request_fingerprint,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_owner_binding import (
    REQUEST_OWNER_KEY,
    bind_request_owner,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import admin_channel_identity as identities
from agent_py_agent.agent.user_space.home_layout import home_paths


@pytest.fixture
def context(tmp_path, monkeypatch):
    home = (tmp_path / "home").resolve()
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    assert home != (Path.home() / ".my-agent").resolve()
    paths = gateway_paths_from_root(tmp_path / "gateway")
    config = AgentConfig(my_agent_home=str(home), gateway_per_user_owner_scoping=True,
                         admin_channel_identity_enabled=True)
    host = SimpleNamespace(config=config, home_paths=home_paths(home))

    def prepare_input(request):
        prepared = bind_request_owner(host, request)
        return {**prepared, "metadata": {
            **prepared["metadata"], REQUEST_OWNER_KEY: prepared[REQUEST_OWNER_KEY],
        }}

    return SimpleNamespace(paths=paths, home_root=home, config=config, prepare_input=prepare_input)


def _request():
    request = {"id": "fixture-input", "request_id": "fixture-input", "kind": "ask",
               "goal": "合成正文", "user_id": "fixture-alice",
               "conversation": {"enabled": True, "id": "fixture-thread"},
               "input_media": [{"kind": "image", "ref": "fixture-media-ref"}],
               "metadata": {"channel": "feishu", "user_id": "fixture-alice",
                            "channel_chat_type": "p2p", "client_input_digest": "fixture-digest",
                            "channel_message_id": "fixture-message", "sender_type": "user"}}
    _fingerprint(request)
    return request


def _fingerprint(request):
    request["request_fingerprint"] = gateway_request_fingerprint(request, request["id"])
    request["request_fingerprint_schema"] = GATEWAY_REQUEST_FINGERPRINT_SCHEMA


def _prepare(paths, request=None, *, prepare_request=None):
    with delivery.gateway_input_transition(paths, "fixture-input"):
        return delivery.load_or_prepare_gateway_input_locked(
            paths, request_id="fixture-input", client_input_digest="fixture-digest",
            client_message_id="fixture-message", guidance_dedupe_key="fixture-guidance",
            prepared_request=request or _request(),
            prepare_request=prepare_request,
        )


def test_standalone_prepare_keeps_original_input_and_does_not_read_binding(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))

    def unexpected(*_args, **_kwargs):
        pytest.fail("未请求 owner 绑定时不得新增绑定读取")

    monkeypatch.setattr(identities, "read_private_config_json", unexpected)
    paths = gateway_paths_from_root(tmp_path / "gateway")
    request = _request()
    receipt, created = _prepare(paths, request)
    assert created and receipt.prepared_request == request
