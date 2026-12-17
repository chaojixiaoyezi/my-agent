"""One admitted owner-ledger page; tests do not start a gateway or discover host processes."""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import bounded_walk
from agent_py_agent.agent.conversation import ledger_gc, store_ledger_retention
from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.user_space import storage_lanes
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.tests.test_old_transition_lock_stock import _NOW, _directories, _lock

# Distribution only, no production identities, names, contents or path fragments.
_CENSUS = (658,) * 15 + (659,) * 52 + (713,) * 67 + (772,)


def _seed_census(home):
    for scope, (count, (directory, _)) in enumerate(zip(_CENSUS, _directories(home.owner_home_dir, 135), strict=True)):
        directory.mkdir(parents=True)
        for i in range(count):
            _lock(directory / f'.gwreq-msg-{i:032x}.transition.lock')
        for i in range(2 + (scope < 74)):
            (directory / f'other-{i}.keep').touch(exist_ok=False)


def _call(home, tick, cursor, *, commit=None, max_items=128):
    request = storage_lanes.StorageLaneRequest(
        'conversation_ledgers', home, _NOW + tick * 60, cursor,
        storage_lanes.StorageLaneBudget(max_items, 8 << 20, None), False, False, None, commit,
    )
    return store_ledger_retention.maintain_conversation_ledgers_lane(request)


def _scope(tmp_path, owner):
    home = ensure_my_agent_home(tmp_path)
    if owner == 'feishu':
        home = home_paths_with_owner(home, ensure_owner_home(home.root, OwnerIdentity.provider_user('feishu', 'ou-stock-fixture')))
    directory = next(_directories(home.owner_home_dir, 1))[0]
    directory.mkdir(parents=True)
    return home, directory


@pytest.mark.parametrize('owner', ('local', 'feishu'))
def test_nogate_does_not_duplicate_the_same_companion_lookup(tmp_path, monkeypatch, owner):
    home, directory = _scope(tmp_path, owner)
    name = '.example.transition.lock'
    _lock(directory / name)
    checks = []
    original = gateway_io._lock_data_exists_at

    def observe(fd, leaf):
        if leaf == name:
            checks.append(leaf)
        return original(fd, leaf)

    monkeypatch.setattr(gateway_io, '_lock_data_exists_at', observe)
    monkeypatch.setattr(ledger_gc, '_lock_data_exists_at', observe)
    cursor = {}
    removed = 0
    for tick in range(1, 65):
        receipt = _call(home, tick, cursor)
        cursor = json.loads(json.dumps(receipt['cursor']))
        removed += receipt['deleted_items']
        if not (directory / name).exists():
            break
    assert removed == 1 and not (directory / name).exists()
    # Exactly one absent-companion check before flock and another under flock.
    assert len(checks) == 2


@pytest.mark.parametrize('owner', ('local', 'feishu'))
def test_resume_charges_only_real_deletions_and_respects_retained_items(tmp_path, owner):
    fcntl = pytest.importorskip('fcntl')
    home, directory = _scope(tmp_path, owner)
    files = [_lock(directory / f'.gwreq-msg-{i:032x}.transition.lock') for i in range(41)]
    young = _lock(directory / '.young.transition.lock', _NOW)
    busy = _lock(directory / '.busy.transition.lock')
    pair = _lock(directory / '.paired.transition.lock')
    data = pair.with_suffix('')
    data.write_bytes(b'paired')
    plain = directory / 'other.keep'
    plain.write_bytes(b'plain')
    many = _lock(directory / '.multiple.transition.lock')
    alias = directory / 'second-name.keep'
    os.link(many, alias)
    # Both static fixtures are born here and stay here. No path or link is replaced.
    link = directory / '.soft.transition.lock'
    link.symlink_to(plain.name)
    keep = (young, busy, pair, data, plain, many, alias, link)

    def identities():
        return [(p.lstat().st_ino, p.lstat().st_nlink,
                 os.readlink(p) if p.is_symlink() else p.read_bytes()) for p in keep]

    original = identities()
    cursor, removed = {}, 0
    with busy.open('rb+') as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for tick in range(1, 81):
            receipt = _call(home, tick, cursor, max_items=7)
            cursor = json.loads(json.dumps(receipt['cursor']))
            removed += receipt['deleted_items']
            assert 0 <= receipt['items'] <= 7 and removed == sum(not p.exists() for p in files)
            if removed == len(files):
                break
        assert removed == len(files)
        assert identities() == original


def test_real_commit_gate_still_refuses_before_unlink(tmp_path):
    home, directory = _scope(tmp_path, 'local')
    _lock(directory / '.young.transition.lock', _NOW)
    pair = _lock(directory / '.paired.transition.lock')
    pair.with_suffix('').write_bytes(b'data')
    prior = {}
    for tick in range(1, 41):
        def refuse(_op):
            raise ValueError('test gate refusal')

        receipt = _call(home, tick, prior, commit=refuse)
        prior = json.loads(json.dumps(receipt['cursor']))
        if receipt['complete']:
            break
    assert receipt['complete']
    old = _lock(directory / '.including-gate.transition.lock')
    with pytest.raises(ValueError, match='test gate refusal'):
        for tick in range(1, 41):
            prior = _call(home, tick, prior, commit=refuse)['cursor']
    assert old.exists() and pair.exists()


def test_census_clears_in_1440_admitted_minutes_at_fixed_per_file_cost(tmp_path, monkeypatch):
    # Isolate the pacing decision from host load. These clocks advance after the
    # real proof/unlink; the paired benchmark is the separate real-clock check.
    home = ensure_my_agent_home(tmp_path)
    _seed_census(home)
    wall, cpu = [100.0], [1.0]
    clock = SimpleNamespace(monotonic=lambda: wall[0], thread_time=lambda: cpu[0])
    for module in (ledger_gc, bounded_walk, storage_lanes, store_ledger_retention):
        monkeypatch.setattr(module, 'time', clock, raising=False)
    proof = ledger_gc._cleanup_orphan_lock_at

    def timed(*args, **kwargs):
        accepted = proof(*args, **kwargs)
        if accepted:
            wall[0] += .00065
            cpu[0] += .00020
        return accepted

    monkeypatch.setattr(ledger_gc, '_cleanup_orphan_lock_at', timed)
    cursor, removed = {}, 0
    for tick in range(1, 1441):
        receipt = _call(home, tick, cursor)
        assert not receipt['errors'] and 0 <= receipt['items'] <= 128
        cursor = json.loads(json.dumps(receipt['cursor']))
        removed += receipt['deleted_items']
        if removed == sum(_CENSUS):
            break
    left = plain = 0
    for directory, _ in _directories(home.owner_home_dir, 135):
        for name in os.listdir(directory):
            if name.endswith('.lock'):
                left += 1
            else:
                plain += name.endswith('.keep')
    assert (removed, left, plain) == (sum(_CENSUS), 0, 344)
