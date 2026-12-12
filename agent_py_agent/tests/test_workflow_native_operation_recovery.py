from dataclasses import replace

import pytest


@pytest.mark.parametrize('field', ['owner_id', 'task_id', 'scope_key', 'item_key'])
def test_business_item_identity_different_authoritative_partition_is_independent(field):
    from agent_py_agent.agent.contracts.idempotency import BusinessEffectIdentity
    identity = BusinessEffectIdentity('owner-a', 'task-a', 'space-config-version-a', 'item-a')
    assert replace(identity, **{field: 'different'}).operation_id != identity.operation_id
