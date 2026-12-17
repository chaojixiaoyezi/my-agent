"""Registration and single-scope census only: no migration, daemon, or real home."""
from __future__ import annotations

import importlib
import sqlite3
from contextlib import closing
from dataclasses import replace
from importlib.util import find_spec

import pytest

PACKAGE = 'agent_py_agent.agent.user_space.'
MAIN = ('local', 'main')
FEISHU = ('providers', 'feishu', 'users', 'demo')
RELEASES = ('main', '20261217.1', '20261208.1')
FAMILIES = {
    'w_short_body', 'w_long_body', 'w_root_lock', 'd_bundle', 'f_fact', 'g_receipt',
    'c_thread', 'c_message', 'c_usage', 'c_persona', 'run_workspace', 'run_tool_output',
    'run_wake', 'run_task', 'run_history', 'run_scheduler', 'run_telemetry',
    'run_legacy_workflow', 'run_outbound',
}


def _module(name):
    assert find_spec(PACKAGE + name) is not None, f'missing P0 contract: {name}'
    return importlib.import_module(PACKAGE + name)


def _roots(tmp, owner):
    root = tmp.resolve().joinpath('owners', *owner)
    ws = root / 'workspace/runtime/workspaces/desk'
    ws.mkdir(parents=True, mode=0o700)
    # K0 binds the physical owner root and existing runtime DB, not its business rows.
    with closing(sqlite3.connect(root / 'runtime.db')) as db:
        db.execute('CREATE TABLE synthetic(n INTEGER)')
    (root / 'runtime.db').chmod(0o600)
    _store(ws)
    return root, ws


def _store(ws, generation='1' * 32):
    store = ws / 'local_store'
    store.mkdir(mode=0o700, exist_ok=True)
    path = store / 'local.db'
    with closing(sqlite3.connect(path)) as db:
        db.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT)')
        db.execute("INSERT INTO metadata VALUES('events_db_identity', ?)", (generation,))
        db.commit()
    path.chmod(0o600)


def _legacy(api):
    return lambda key: api.Head(key, api.Authority.LEGACY)


def _present(api):
    return lambda key: api.Observation(key, api.Presence.PRESENT)


def _request(api, roots, *, head=None, old=None):
    return api.resolve_source(*roots, 'g_receipt', ('req-demo', 'attempt-a', 'lease-a'),
                              read_head=_legacy(api) if head is None else head,
                              read_legacy=_present(api) if old is None else old)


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
    assert 'agent/subagents/coordination.py' in registry.DOMAINS['w_root_lock'].readers_for('20261217.1')
    # An existing family with empty export or one unbound release is invalid too.
    with pytest.raises(ValueError):
        replace(g, export_target='')
    with pytest.raises(ValueError):
        replace(g, readers=replace(g.readers, previous=()))


def test_new_registry_is_not_activation():
    registry = _module('fr_domain_registry')
    control = importlib.import_module(PACKAGE + 'storage_control')
    assert {d.name for d in control.domains()}.isdisjoint(registry.DOMAINS)


def test_same_request_in_two_owners_has_distinct_physical_keys(tmp_path):
    api = _module('fr_source_identity')
    a, b = (_roots(tmp_path, owner) for owner in (MAIN, FEISHU))
    first, second = (_request(api, roots) for roots in (a, b))
    assert first.state == second.state == api.Presence.PRESENT
    assert first.identity.key == second.identity.key == ('req-demo', 'attempt-a', 'lease-a')
    assert first.identity.namespace.physical_owner != second.identity.namespace.physical_owner
    assert first.identity != second.identity and _request(api, a).identity == first.identity


@pytest.mark.parametrize('owner', [MAIN, FEISHU])
def test_unreadable_unknown_and_exact_absence_are_different(tmp_path, owner):
    api = _module('fr_source_identity')
    roots = _roots(tmp_path, owner)
    def read_failure(_key):
        raise PermissionError('synthetic: cannot read source')
    unknown = _request(api, roots, old=read_failure)
    absent = _request(api, roots, old=lambda key: api.Observation(key, api.Presence.ABSENT))
    assert unknown.state == api.Presence.UNKNOWN and unknown.reason
    assert absent.state == api.Presence.ABSENT and absent.identity == unknown.identity
    # Losing the witness root is not evidence of absence of any key inside it.
    assert _request(api, (roots[0], roots[1].with_name('not-in-inventory'))).state == api.Presence.UNKNOWN


@pytest.mark.parametrize('owner', [MAIN, FEISHU])
def test_committed_tombstone_or_unavailable_head_never_uses_old_shadow(tmp_path, owner):
    api = _module('fr_source_identity')
    roots = _roots(tmp_path, owner)
    legacy = _request(api, roots)
    calls = []
    def old(key):
        calls.append(key)
        return legacy
    deleted = _request(api, roots, head=lambda key: api.Head(key, api.Authority.TOMBSTONE), old=old)
    assert deleted.state == api.Presence.ABSENT and deleted.identity == legacy.identity
    unknown = _request(api, roots, head=lambda key: None, old=old)
    assert unknown.state == api.Presence.UNKNOWN and not calls
    current = _request(api, roots, head=lambda key: api.Head(key, api.Authority.PRESENT), old=old)
    assert current.state == api.Presence.PRESENT and not calls


def test_new_workspace_incarnation_does_not_consume_prefetched_old_evidence(tmp_path):
    api = _module('fr_source_identity')
    root, ws = _roots(tmp_path, MAIN)
    old = _request(api, (root, ws))
    ws.rename(ws.with_name('previous'))
    ws.mkdir(mode=0o700)
    _store(ws)
    current = _request(api, (root, ws), old=lambda key: old)
    assert current.identity.namespace.workspace != old.identity.namespace.workspace
    assert current.state == api.Presence.UNKNOWN


def test_page_keeps_unknown_and_does_not_advance_over_incomplete_evidence(tmp_path):
    api = _module('fr_source_identity')
    roots = _roots(tmp_path, FEISHU)
    keys = (('first', 'a', 'L'), ('second', 'b', 'L'))
    def first_page(ns, cursor, limit):
        assert cursor is None and limit == 2
        return api.KeyPage(ns, keys, 'p2', False)
    def unresolved(key):
        if key.key == keys[1]:
            raise FileNotFoundError('source inventory is unavailable')
        return api.Observation(key, api.Presence.PRESENT)
    args = (*roots, 'g_receipt')
    page = api.enumerate_sources(*args, cursor=None, limit=2, read_page=first_page,
                                 read_head=_legacy(api), read_legacy=unresolved)
    assert [r.state for r in page.rows] == [api.Presence.PRESENT, api.Presence.UNKNOWN]
    assert not page.complete and page.next_cursor is None and page.reason
    again = api.enumerate_sources(*args, cursor=None, limit=2, read_page=first_page,
                                  read_head=_legacy(api), read_legacy=_present(api))
    assert not again.complete and again.next_cursor.position == 'p2' and not again.reason
    end = api.enumerate_sources(*args, cursor=again.next_cursor, limit=2,
                                read_page=lambda ns, cursor, limit: api.KeyPage(ns, (), None, True),
                                read_head=_legacy(api), read_legacy=_present(api))
    assert end.complete and end.rows == () and end.next_cursor is None


def test_retained_logical_store_id_survives_shadow_but_new_id_is_a_new_incarnation(tmp_path):
    api = _module('fr_source_identity')
    roots = _roots(tmp_path, FEISHU)
    old = _request(api, roots)
    db = roots[1] / 'local_store/local.db'
    db.rename(db.with_suffix('.first'))
    _store(roots[1])
    assert _request(api, roots).identity == old.identity
    db.rename(db.with_suffix('.second'))
    _store(roots[1], '2' * 32)
    new = _request(api, roots, old=lambda key: old)
    assert new.state == api.Presence.UNKNOWN and new.identity != old.identity


def test_cutover_during_legacy_observation_cannot_resurrect_shadow(tmp_path):
    api = _module('fr_source_identity')
    roots = _roots(tmp_path, MAIN)
    head = [api.Authority.LEGACY]
    def publish_tombstone(key):
        head[0] = api.Authority.TOMBSTONE
        return api.Observation(key, api.Presence.PRESENT)
    resolved = _request(api, roots, head=lambda key: api.Head(key, head[0]), old=publish_tombstone)
    assert resolved.state == api.Presence.ABSENT


@pytest.mark.parametrize('owner', [MAIN, FEISHU])
def test_original_thread_reader_and_shared_source_forms(tmp_path, owner):
    api = _module('fr_source_identity')
    from agent_py_agent.agent.conversation.store_threads import _read_thread_record_report

    root, ws = _roots(tmp_path, owner)
    path = ws / 'conversations/threads/thread-demo.json'
    path.parent.mkdir(parents=True)
    path.write_text('{"thread_id":"thread-demo","title":"synthetic"}', encoding='utf-8')
    before = {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob('*')}

    def verified_thread(query):
        stored, error = _read_thread_record_report(path)
        assert error is None and stored is not None
        source = api.identity_for_source(query.namespace, {'thread_id': stored.thread_id})
        return api.Observation(source, api.Presence.PRESENT)

    row = api.resolve_source(root, ws, 'c_thread', {'thread_id': 'thread-demo'},
                             read_head=_legacy(api), read_legacy=verified_thread)
    assert row.state == api.Presence.PRESENT and row.identity.key == ('thread-demo',)
    args = dict(read_head=_legacy(api), read_legacy=_present(api))
    locator = api.resolve_source(root, root, 'f_fact', {}, kind='latest_locator', **args)
    fence = api.resolve_source(root, root, 'f_fact', {}, kind='lifecycle_fence', **args)
    assert locator.state == fence.state == api.Presence.PRESENT
    assert locator.identity.key == fence.identity.key == () and locator.identity != fence.identity
    assert locator.identity.namespace.physical_owner == row.identity.namespace.physical_owner
    assert api.resolve_source(root, ws, 'f_fact', {}, kind='latest_locator', **args).state == api.Presence.UNKNOWN
    binding = {'channel': 'demo', 'channel_conversation_id': 'room', 'channel_user_id': ''}
    known_binding = api.resolve_source(root, ws, 'c_thread', binding, kind='binding', **args)
    assert known_binding.identity.key == ('demo', 'room', '') and known_binding.state == api.Presence.PRESENT
    del binding['channel_user_id']
    assert api.resolve_source(root, ws, 'c_thread', binding, kind='binding', **args).state == api.Presence.UNKNOWN
    assert {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob('*')} == before


def test_page_continuation_requires_the_original_scope_and_index_epoch(tmp_path):
    api = _module('fr_source_identity')
    a, b = (_roots(tmp_path, o) for o in (MAIN, FEISHU))
    epoch = ['snapshot-one']
    source = ('first', 'A', 'lease')
    def read_page(ns, position, limit):
        if position is None:
            return api.KeyPage(ns, (source,), 'second-slot', False, epoch=epoch[0])
        assert position == 'second-slot'
        return api.KeyPage(ns, (), None, True, epoch=epoch[0])
    kwargs = dict(limit=1, read_page=read_page, read_head=_legacy(api), read_legacy=_present(api))
    first = api.enumerate_sources(*a, 'g_receipt', cursor=None, **kwargs)
    assert len(first.rows) == 1 and first.next_cursor
    other = api.enumerate_sources(*b, 'g_receipt', cursor=first.next_cursor, **kwargs)
    assert not other.complete and not other.rows and other.next_cursor is None and other.reason
    epoch[0] = 'snapshot-two'
    replaced = api.enumerate_sources(*a, 'g_receipt', cursor=first.next_cursor, **kwargs)
    assert not replaced.complete and not replaced.rows and replaced.next_cursor is None and replaced.reason
