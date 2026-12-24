"""Registration only: no migration, daemon, or real home."""
from __future__ import annotations

import importlib
from dataclasses import replace
from importlib.util import find_spec

import pytest

PACKAGE = 'agent_py_agent.agent.user_space.'
RELEASES = ('main', '20261217.1', '20261208.1')
FAMILIES = {
    'w_short_body', 'w_long_body', 'd_bundle', 'f_fact', 'g_receipt',
    'c_thread', 'c_message', 'c_usage', 'c_persona', 'run_workspace', 'run_tool_output',
    'run_wake', 'run_task', 'run_history', 'run_scheduler', 'run_telemetry',
    'run_legacy_workflow', 'run_outbound',
}


def _module(name):
    assert find_spec(PACKAGE + name) is not None, f'missing P0 contract: {name}'
    return importlib.import_module(PACKAGE + name)


def test_all_families_freeze_real_readers_targets_keys_and_export_order():
    registry = _module('fr_domain_registry')
    assert set(registry.DOMAINS) == FAMILIES
    for name, item in registry.DOMAINS.items():
        assert item.name == name and item.sources and item.key_fields and item.export_order
        assert item.export_target and all(isinstance(s, str) and s for s in item.export_order)
        for release in RELEASES:
            readers = item.readers_for(release)
            assert readers and all(s.endswith('.py') for s in readers), (name, release)
            assert len(set(readers)) == len(readers)
    g = registry.DOMAINS['g_receipt']
    assert g.export_target == 'shared_gateway'
    assert 'agent/gateway_parts/recovery.py' in g.readers_for('20261208.1')
    assert 'agent/workflows/run_store.py' in registry.DOMAINS['run_legacy_workflow'].readers_for('20261208.1')
    # An existing family with empty export or one unbound release is invalid too.
    with pytest.raises(ValueError):
        replace(g, export_target='')
    with pytest.raises(ValueError):
        replace(g, readers=replace(g.readers, previous=()))


def test_new_registry_is_not_activation():
    registry = _module('fr_domain_registry')
    control = importlib.import_module(PACKAGE + 'storage_control')
    assert {d.name for d in control.domains()}.isdisjoint(registry.DOMAINS)
