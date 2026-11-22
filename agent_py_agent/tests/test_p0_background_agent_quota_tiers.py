"""后台代理配额分级复用规范 owner、真实会话线程和原准入。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.background_agents import BackgroundAgentService
from agent_py_agent.agent.conversation.background_team_lifecycle import background_identity
from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.conversation.host_actor import HostChannelActor
from agent_py_agent.agent.conversation.route_mode import _route_capacity
from agent_py_agent.agent.gateway_parts.request_worker import _resolve_request_owner_from_config
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home


class _IdentityService(BackgroundAgentService):
    def _profile(self, requested=None, *, source_profile=""):
        return "echo-profile"


def _service(root, identity, config, *, actor_id="admin", channel="feishu"):
    home = resolve_owner_home(root, identity)
    paths = SimpleNamespace(root=home.root, owner_id=home.owner_id, owner_home_dir=home.home_dir,
                            owner_provider=identity.provider, owner_kind=identity.owner_kind)
    store = ConversationStore(home.home_dir / "conversations")
    source = store.threads.create(owner_id=paths.owner_id, canonical_user_id=actor_id)
    host = SimpleNamespace(config=config, home_paths=paths, conversation_store=store,
                           owner_policy=SimpleNamespace(role="admin", is_admin=True))
    actor = HostChannelActor(paths.owner_id, source.thread_id, "request", channel, "chat", actor_id)
    return _IdentityService(host), actor, source


def _create(service, actor, key):
    return service.create({"space_id": None, "name": key}, actor=actor, idempotency_key=key)["agent"]


@pytest.mark.parametrize("identity", [
    OwnerIdentity.local_user("admin"),
    OwnerIdentity.provider_user("feishu", "admin"),
    OwnerIdentity.provider_group("feishu", "main"),
    OwnerIdentity.provider_user("admin", "main"),
])
def test_ordinary_owner_does_not_get_admin_tier_from_names_or_policy(tmp_path, identity):
    service, actor, source = _service(tmp_path, identity, AgentConfig(max_background_agents=0))
    assert service._read_quota_projection()["limit"] == 2
    _create(service, actor, "first")
    _create(service, actor, "second")
    with pytest.raises(BusinessError, match="BACKGROUND_AGENT_LIMIT_REACHED") as error:
        _create(service, actor, "third")
    assert error.value.details["used"] == error.value.details["limit"] == 2
    assert service.quota_summary(actor=actor)["available"] == 0
    assert service._read_quota_projection()["limit"] == 2
    assert _route_capacity(service.host, source, actor_id="admin", channel=actor.channel)["limit"] == 2


def test_main_and_authoritatively_bound_private_admin_use_same_owner_tier(tmp_path):
    config = AgentConfig(admin_channel_identity_enabled=True, gateway_per_user_owner_scoping=True)
    root = tmp_path / "home"
    root.mkdir()
    bind_admin_channel_identity(root, "feishu", "verified-administrator")
    identity = _resolve_request_owner_from_config(config, {
        "user_id": "verified-administrator", "metadata": {"channel": "feishu", "channel_chat_type": "p2p"},
    }, root)
    assert identity == OwnerIdentity.local_main()
    main, local_actor, _ = _service(root, OwnerIdentity.local_main(), config, actor_id="local", channel="local")
    admin, bound_actor, source = _service(root, identity, config, actor_id="verified-administrator")
    _create(main, local_actor, "main")
    _create(admin, bound_actor, "second")
    _create(admin, bound_actor, "third")
    assert (_route_capacity(admin.host, source)["used"], admin.quota_summary(actor=bound_actor)["limit"]) == (3, 8)
    assert main._read_quota_projection()["used"] == 3

    for spoof, meta in (
        ("admin", {"channel": "feishu", "channel_chat_type": "p2p", "is_admin": True}),
        ("verified-administrator", {"channel": "feishu", "channel_chat_type": "group", "channel_chat_id": "group"}),
    ):
        other = _resolve_request_owner_from_config(config, {"user_id": spoof, "metadata": meta}, root)
        assert other != identity
        ordinary, actor, _source = _service(root, other, config, actor_id=spoof)
        assert ordinary.quota_summary(actor=actor)["limit"] == 2


@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), OwnerIdentity.local_user("normal")])
def test_zero_live_changes_and_downgrade_use_existing_identities(tmp_path, identity):
    config = AgentConfig(max_background_agents=0, max_background_agents_per_user=0)
    service, actor, source = _service(tmp_path, identity, config)
    first = _create(service, actor, "first")
    retired = service.transition(first["agent_id"], "retire", actor=actor,
        expected_revision=first["revision"], idempotency_key="retire")["agent"]
    second = _create(service, actor, "second")
    _create(service, actor, "third")
    assert _route_capacity(service.host, source)["unlimited"] is True
    field = "max_background_agents" if identity == OwnerIdentity.local_main() else "max_background_agents_per_user"
    setattr(config, field, 1)
    assert service.quota_summary(actor=actor)["over_limit"] is True
    assert background_identity(service.store.threads.require(second["agent_id"])).identity_state == "available"
    with pytest.raises(BusinessError, match="BACKGROUND_AGENT_LIMIT_REACHED"):
        service.transition(first["agent_id"], "restore", actor=actor, expected_revision=retired["revision"],
                           idempotency_key="restore")
    setattr(config, field, 0)
    service.transition(first["agent_id"], "restore", actor=actor, expected_revision=retired["revision"],
                       idempotency_key="restore")
    assert _route_capacity(service.host, source)["used"] == 3


def test_concurrent_create_and_projection_share_trusted_quota_config(tmp_path):
    identity = OwnerIdentity.local_user("ordinary")
    service, actor, _ = _service(tmp_path, identity, AgentConfig(max_background_agents_per_user=0))
    service.quota_config = AgentConfig(max_background_agents_per_user=2)

    def create(index):
        try:
            return _create(service, actor, str(index))["agent_id"]
        except BusinessError as error:
            assert error.error_code == "BACKGROUND_AGENT_LIMIT_REACHED"
            return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        result = list(pool.map(create, range(10)))
    assert sum(item is not None for item in result) == 2
    assert service.quota_summary(actor=actor)["limit"] == service._read_quota_projection()["limit"] == 2


def test_read_failure_keeps_ordinary_tier_and_unknown_usage(tmp_path):
    config = AgentConfig(max_background_agents=9, max_background_agents_per_user=3)
    service, actor, source = _service(tmp_path, OwnerIdentity.local_user("plain"), config)
    service.store.storage.thread_path(source.thread_id).unlink()
    facts = _route_capacity(service.host, source, actor_id="admin", channel=actor.channel)
    assert facts["limit"] == 3 and facts["known"] is False and facts["used"] is None
    assert not (service.store.storage.root / ".background-agent-quota.sqlite3").exists()


def test_create_and_restore_cannot_take_same_ordinary_slot(tmp_path):
    service, actor, _ = _service(tmp_path, OwnerIdentity.local_user("racing"), AgentConfig())
    first = _create(service, actor, "first")
    _create(service, actor, "second")
    retired = service.transition(first["agent_id"], "retire", actor=actor,
        expected_revision=first["revision"], idempotency_key="retire")["agent"]

    def make():
        return _create(service, actor, "competing-create")

    def restore():
        return service.transition(first["agent_id"], "restore", actor=actor, expected_revision=retired["revision"],
                                  idempotency_key="competing-restore")["agent"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(action) for action in (make, restore)]
        codes = []
        for future in pending:
            try:
                assert future.result()["identity_state"] == "available"
                codes.append("admitted")
            except BusinessError as error:
                codes.append(error.error_code)
    assert sorted(codes) == ["BACKGROUND_AGENT_LIMIT_REACHED", "admitted"]
    assert service.quota_summary(actor=actor)["used"] == 2
