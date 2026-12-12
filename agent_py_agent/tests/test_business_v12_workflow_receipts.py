from __future__ import annotations

import pytest

from agent_py_agent.tests.test_business_v12_background_scheduling import (  # noqa: F401 - pytest fixture
    call,
    native,
    ok,
)


def refused(native, action, params, code, **extra):  # noqa: F811
    status, payload = call(native, action, params, **extra)
    assert (status, payload['error']['code'], payload['effect_outcome']) == (409, code, 'not_started'), payload
    return payload


def test_space_name_conflict_is_not_retryable_and_preserves_original(native):  # noqa: F811
    original = ok(native, 'spaces.create', {'name': '同名空间'}, idempotency_key='space-conflict-create-001')
    payload = refused(native, 'spaces.create', {'name': '同名空间'}, 'SPACE_NAME_CONFLICT',
                      idempotency_key='space-conflict-create-002')
    assert payload['error']['retryable'] is False
    after = ok(native, 'spaces.get', {'space_id': original['space_id']})
    assert after['space']['revision'] == original['revision']
    assert after['space']['name'] == original['name']


@pytest.mark.parametrize('code', ['SPACE_NAME_CONFLICT', 'ASSET_VERSION_CONFLICT', 'BINDING_CONFLICT',
                                  'SOURCE_INTENT_CONFLICT'])
def test_deterministic_catalog_conflicts_keep_not_started_outcome(code):
    from agent_py_agent.agent.conversation.business_access import BusinessError
    from agent_py_agent.agent.gateway_parts.business_api import _error_code

    assert _error_code(BusinessError(code)) == (code, 409, 'not_started')
