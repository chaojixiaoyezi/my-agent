"""W3 重试、租户桶与模型选择合同；后端和时钟均为确定性替身。"""
from collections import OrderedDict
from dataclasses import fields
from io import BytesIO
from urllib.error import HTTPError, URLError

import pytest

from agent_py_agent.agent.backends import gateway_helpers as gateway
from agent_py_agent.agent.backends.base import BackendOptions
from agent_py_agent.agent.backends.openai_chat import OpenAICompatibleBackend
from agent_py_agent.agent.llm_scale.rate_limiter import TenantRateLimiter
from agent_py_agent.agent.settings import AgentConfig


def request(**values):
    return gateway.GatewayRequest(api_base='https://provider.invalid', api_key='test',
        path='/model', payload={}, headers={}, timeout=30, **values)


def test_retry_envelope_default_is_anchor_tuple(monkeypatch):
    assert 'retry_backoff_seconds' in {item.name for item in fields(gateway.GatewayRequest)}
    assert request().retry_backoff_seconds == ()
    waits, attempts = [], []

    def open_request(*args, **kwargs):
        attempts.append(1)
        raise HTTPError('https://provider.invalid', 503, 'temporary', {}, BytesIO(b'{}'))

    monkeypatch.setattr(gateway, '_gateway_urlopen', open_request)
    monkeypatch.setattr(gateway, '_provider_retry_wait', waits.append)
    with pytest.raises(HTTPError):
        gateway._open_gateway_request(request())
    assert waits == [2.0, 5.0, 15.0]
    assert len(attempts) == 4


@pytest.mark.parametrize('network', [False, True])
def test_request_retry_override_controls_count_and_delays(monkeypatch, network):
    assert 'retry_backoff_seconds' in {item.name for item in fields(gateway.GatewayRequest)}
    waits, attempts = [], []

    def open_request(*args, **kwargs):
        attempts.append(1)
        if network:
            raise URLError('connection reset')
        raise HTTPError('https://provider.invalid', 503, 'temporary', {}, BytesIO(b'{}'))

    monkeypatch.setattr(gateway, '_gateway_urlopen', open_request)
    monkeypatch.setattr(gateway, '_provider_retry_wait', waits.append)
    with pytest.raises((HTTPError, URLError)):
        gateway._open_gateway_request(request(retry_backoff_seconds=(0.0, 7.0)))
    assert len(attempts) == 3
    assert waits == [0.0, 7.0]
    attempts.clear()
    waits.clear()
    with pytest.raises((HTTPError, URLError)):
        gateway._open_gateway_request(request(retry_backoff_seconds=(0.0, 7.0), max_retries=0))
    assert len(attempts) == 1 and waits == []


def test_retry_after_keeps_original_cap(monkeypatch):
    assert 'retry_backoff_seconds' in {item.name for item in fields(gateway.GatewayRequest)}
    waits = []

    def open_request(*args, **kwargs):
        raise HTTPError('https://provider.invalid', 429, 'rate', {'Retry-After': '900'}, BytesIO(b'{}'))

    monkeypatch.setattr(gateway, '_gateway_urlopen', open_request)
    monkeypatch.setattr(gateway, '_provider_retry_wait', waits.append)
    with pytest.raises(HTTPError):
        gateway._open_gateway_request(request(retry_backoff_seconds=(1.0,)))
    assert waits == [120.0]
    waits.clear()
    with pytest.raises(HTTPError):
        gateway._open_gateway_request(request(retry_backoff_seconds=(1.0,), retry_after_max_seconds=30.0))
    assert waits == [30.0]


def test_backend_freezes_config_retry_override_in_request():
    backend = OpenAICompatibleBackend(BackendOptions(api_base='https://provider.invalid',
        api_key='test', model_name='test-model'))
    assert backend._gateway_request('/model', {}, {}).retry_backoff_seconds == ()

    backend.config = AgentConfig(model_retry_backoff_seconds=[0.0, 3.0])
    built = backend._gateway_request('/model', {}, {})
    backend.config.model_retry_backoff_seconds.append(9.0)
    assert built.retry_backoff_seconds == (0.0, 3.0)
    assert backend._gateway_request('/model', {}, {}).retry_backoff_seconds == (0.0, 3.0, 9.0)


def test_tenant_reset_is_scoped_and_does_not_iterate_other_buckets(monkeypatch):
    limiter = TenantRateLimiter(0, 2, clock=lambda: 0)
    assert callable(getattr(limiter, 'reset', None))
    assert limiter.allow('alice', 2) and limiter.allow('bob', 2)
    assert not limiter.allow('alice') and not limiter.allow('bob')

    class ObservedBuckets(OrderedDict):
        pass

    def forbid_scan(*args):
        raise AssertionError('reset must not scan tenants')

    class PointOnlyShards(list):
        __iter__ = forbid_scan

    for shard in limiter._shards:
        shard.buckets = ObservedBuckets(shard.buckets)
    with monkeypatch.context() as guard:
        guard.setattr(limiter, '_shards', PointOnlyShards(limiter._shards))
        for method in ('__iter__', '__reversed__', 'keys', 'items', 'values'):
            guard.setattr(ObservedBuckets, method, forbid_scan)
        limiter.reset('alice')
        limiter.reset('missing')

    assert limiter.allow('alice', 2)
    assert not limiter.allow('bob')
    assert limiter.tenant_count() == 2












def task_for(api, **updates):
    from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft
    store = api.agent.conversation_store
    task = store.session_tasks.create(SessionTaskDraft(sender_thread_id=api.tid, target_thread_id=api.tid,
        goal='测试任务'))
    if isinstance(task, tuple):
        task = task[0]
    return task
