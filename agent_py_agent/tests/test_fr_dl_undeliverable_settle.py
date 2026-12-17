"""Frozen transport routes, not the optional chat metadata, determine host-spool admission."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter import delivery
from agent_py_agent.agent.adapter.delivery import (
    GatewayReplyDeliveryStore,
    PendingGatewayReply,
    deliver_host_envelope,
)
from agent_py_agent.agent.capability.channel_message_tool import SendMessageTool
from agent_py_agent.agent.contracts.error_taxonomy import error_contract
from agent_py_agent.agent.conversation.channels import ChannelTargetDecision
from agent_py_agent.agent.delivery import (
    ChannelAdapterRegistry,
    ChannelCapabilities,
    DeliveryContext,
    DeliveryService,
    ReplyEnvelope,
)

_MSG = ReplyEnvelope('合成回执样例')
_CAPS = ChannelCapabilities(text=True, proactive=True, reply=True, component_receipts=True,
                            provider_idempotency=True, provider_idempotency_window_seconds=3600)
_CODE = 'DELIVERY_TARGET_MISSING'


class Recorder:
    """No SDK, transport, model, subprocess or provider credential."""
    provider_idempotent_delivery = True
    provider_idempotency_window_seconds = 3600

    def __init__(self, *, accept=True):
        self.accept = accept
        self.attempts = self.confirmations = 0

    def send_message(self, target, message):
        self.attempts += 1
        self.confirmations += self.accept
        return self.accept


def _service(*, accept=True, validator=None):
    adapter = Recorder(accept=accept)
    registry = ChannelAdapterRegistry()
    registry.register_adapter('feishu', adapter, capabilities=_CAPS, target_validator=validator)
    return DeliveryService(registry), adapter


def _route(target='ou_fixture'):
    return DeliveryContext('feishu', target, mode='proactive', idempotency_key='fixture-key')


@pytest.mark.parametrize('owner', ('local/main', 'providers/feishu/users/ou_fixture'))
@pytest.mark.parametrize('target', ('', '   ', 'no-such-receive-id', 'oc_room:thread:topic'))
def test_new_invalid_effective_host_target_refused_before_any_spool_file(tmp_path, owner, target):
    store = GatewayReplyDeliveryStore(tmp_path / owner / 'data' / 'channel-delivery')
    service, recorder = _service()
    result = deliver_host_envelope(service, store, _route(target), _MSG)
    assert (result.delivery_status, result.error_code, result.effect_outcome, result.receipt_id) == (
        'rejected', _CODE, 'not_started', '')
    assert not store.root.exists()
    assert recorder.attempts == 0


@pytest.mark.parametrize('target', ('', 'not-a-receive-id'))
@pytest.mark.parametrize('components', (True, False))
def test_message_tool_reports_missing_bound_recipient_not_generic_unavailability(tmp_path, target, components):
    service, recorder = _service()
    service.registry.register_adapter('feishu', recorder, capabilities=replace(_CAPS, component_receipts=components))
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_id='providers/feishu/users/ou_fixture',
        owner_provider='feishu', owner_home_dir=tmp_path), config=SimpleNamespace(my_agent_owner_id=target),
        delivery_service=service)
    result = SendMessageTool(agent).execute({'message': '合成回执样例'})
    assert (result.ok, result.error_code, result.effect_outcome) == (False, _CODE, 'not_started')
    assert '未发送' in result.output and '接收' in result.output
    assert not (tmp_path / 'data' / 'channel-delivery').exists() and recorder.attempts == 0


def test_target_refusal_is_not_normalized_away_by_the_tool_contract():
    contract = error_contract(_CODE)
    assert contract.code == _CODE and not contract.retryable


@pytest.mark.parametrize('owner', ('local/main', 'providers/feishu/users/ou_fixture'))
@pytest.mark.parametrize('target', ('ou_fixture', 'oc_fixture'))
def test_real_target_without_chat_metadata_retries_and_recovers_once(tmp_path, monkeypatch, owner, target):
    now = [1000.]
    monkeypatch.setattr(delivery.time, 'time', lambda: now[0])
    root = tmp_path / owner / 'data' / 'channel-delivery'
    store = GatewayReplyDeliveryStore(root)
    service, recorder = _service(accept=False)
    context = _route(target)
    deliver_host_envelope(service, store, context, _MSG)
    pending, = store.pending()
    assert (pending.user_id, pending.channel_chat_id, pending.channel_chat_type) == (target, '', '')
    assert (pending.delivery_attempts, pending.next_delivery_at, store.due(1002.)) == (1, 1001., [])
    assert not store.was_sent(pending.stable_id)
    now[0] = 1002.
    recorder.accept = True
    for _ in range(2):
        assert deliver_host_envelope(service, GatewayReplyDeliveryStore(root), context, _MSG).delivery_status == 'sent'
    assert (recorder.attempts, recorder.confirmations) == (2, 1)


@pytest.mark.parametrize('durable', (False, True))
def test_prior_pending_survives_validator_change_without_false_not_started(tmp_path, durable):
    store = GatewayReplyDeliveryStore(tmp_path / 'owner' if durable else None)
    context = _route()
    service, recorder = _service(accept=False)
    deliver_host_envelope(service, store, context, _MSG)
    pending, = store.pending()
    service.registry.register_adapter('feishu', recorder, capabilities=_CAPS,
        target_validator=lambda channel, _target: ChannelTargetDecision(False, channel, 'unknown', 'CHANNEL_TARGET_INVALID'))
    result = deliver_host_envelope(service, store, context, _MSG)
    assert result.delivery_status == 'unknown' and result.effect_outcome != 'not_started'
    assert (store.pending(), store.terminal_receipt(pending.stable_id), recorder.attempts) == ([pending], None, 1)


def test_prior_sent_stays_sent_and_other_spool_does_not_supply_evidence(tmp_path):
    shared = GatewayReplyDeliveryStore(tmp_path / 'gateway' / 'channel-delivery')
    owner = GatewayReplyDeliveryStore(tmp_path / 'local' / 'main' / 'data' / 'channel-delivery')
    service, recorder = _service()
    shared.put_if_absent(PendingGatewayReply('host-delivery:fixture-key', 'feishu', 'ou_fixture', 'om_fixture'))
    assert deliver_host_envelope(service, owner, _route(''), _MSG).error_code == _CODE
    assert len(shared.pending()) == 1 and not owner.root.exists()
    assert deliver_host_envelope(service, owner, _route(), _MSG).delivery_status == 'sent'
    service.registry.register_adapter('feishu', recorder, capabilities=_CAPS,
        target_validator=lambda channel, _target: ChannelTargetDecision(False, channel, 'unknown', 'CHANNEL_TARGET_INVALID'))
    assert deliver_host_envelope(service, owner, _route(), _MSG).delivery_status == 'sent'
    assert len(shared.pending()) == 1 and recorder.confirmations == 1


def test_registered_route_contract_not_hard_coded_or_mistaken_for_adapter_health():
    def custom(channel, target):
        return ChannelTargetDecision(target == 'fixture-route', channel, 'configured')

    service, recorder = _service(validator=custom)
    store = GatewayReplyDeliveryStore(None)
    assert deliver_host_envelope(service, store, _route('fixture-route'), _MSG).delivery_status == 'sent'
    assert recorder.confirmations == 1
    registry = ChannelAdapterRegistry()
    registry.register_factory('feishu', lambda: None, capabilities=_CAPS, configured=False)
    result = DeliveryService(registry).deliver(_route('ou_fixture'), _MSG)
    assert (result.delivery_status, result.error_code) == ('unavailable', 'CHANNEL_ADAPTER_UNAVAILABLE')


@pytest.mark.parametrize('case', ('missing_owner_target', 'invalid_owner_target', 'missing_admin_binding'))
def test_model_facing_registry_explains_the_refusal(tmp_path, case):
    from agent_py_agent.agent.capability.config import CapabilityConfig
    from agent_py_agent.agent.local_storage import LocalStore
    from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams
    from agent_py_agent.tests._tool_runtime_harness import execute_registry_test_call

    local = case == 'missing_admin_binding'
    owner_id = 'local/main' if local else 'providers/feishu/users/ou_fixture'
    owner = tmp_path / 'owners' / owner_id
    owner.mkdir(parents=True)
    service, recorder = _service()
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_id=owner_id, owner_provider='local' if local else 'feishu',
        owner_kind='main' if local else 'user', owner_home_dir=owner, root=tmp_path),
        config=SimpleNamespace(my_agent_owner_id='invalid-target' if case == 'invalid_owner_target' else '',
                               admin_channel_identity_enabled=local),
        _capability_config_runtime_snapshot=SimpleNamespace(config=CapabilityConfig(admin_message_channels=['feishu'])),
        delivery_service=service)
    store = LocalStore(owner / 'data' / 'local.db', enable_fts=False)
    registry = ToolRegistry(ToolRegistryParams(workspace_root=owner, max_chars=6000, max_entries=200, max_matches=50,
        web_max_chars=12000, http_timeout=30, catalog_limit=20, retrieval_limit=3, vector_search_enabled=False,
        operation_store=store, operation_store_required=True, operation_owner_id=owner_id))
    registry.register(SendMessageTool(agent))
    result = execute_registry_test_call(registry, 'send_message', {'message': '合成回执样例'}, run_id='fixture-run',
        trusted_run_context={'run_scope': {'request_id': 'fixture-request', 'task_id': 'fixture-run',
                                          'owner_type': 'user', 'owner_id': owner_id}})
    assert not result.ok and result.reported_error_code == _CODE and result.effect_outcome == 'not_started'
    assert '未发送' in (result.output + str(result.metadata))
    assert not (owner / 'data' / 'channel-delivery').exists() and recorder.attempts == 0
