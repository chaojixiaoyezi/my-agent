"""Cold-owner transition-lock stock. No listener, model, or live home."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.user_space import directory_paging
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.cli.gateway_loops import (
    STARTUP_GRACE_WINDOW_SECONDS,
    _GatewayOwnerMaintenanceController,
)

_DAY = 86_400
_NOW = 1_800_000_000
_DIRS = ('tasks', 'guidance_turn_index')
_FULL = ((140, 100_000), (3, 2_000))


def _owner_roots(home):
    return (home.owner_home_dir, home.root / 'owners' / 'providers' / 'feishu' / 'users' / 'ou-stock-fixture')


def _directories(owner, scopes):
    for index in range(scopes):
        conversation = owner / 'workspace' / 'runtime' / 'workspaces' / f'cold-{index:03}' / 'conversations'
        yield tuple(conversation / name for name in _DIRS)


def _seed(base, shape):
    home = ensure_my_agent_home(base)
    ensure_owner_home(home.root, OwnerIdentity.provider_user('feishu', 'ou-stock-fixture'))
    for owner, (scopes, total) in zip(_owner_roots(home), shape, strict=True):
        weights = [scopes + (index * 37 % scopes) for index in range(scopes)]
        loads = [total * weight // sum(weights) for weight in weights]
        for index in range(total - sum(loads)):
            loads[index] += 1
        offset = 0
        for count, directories in zip(loads, _directories(owner, scopes), strict=True):
            for directory in directories:
                directory.mkdir(parents=True, exist_ok=True)
            for within in range(count):
                key = offset + within
                if within % 89 == 0:
                    name = hashlib.sha256(f'turn-{key}'.encode()).hexdigest()
                    directory = directories[1]
                else:
                    name = ('srun_' if within % 113 == 0 else 'gwreq-msg-') + f'{key:032x}'
                    directory = directories[0]
                path = directory / f'.{name}.transition.lock'
                path.touch(exist_ok=False)
                stamp = _NOW - (2 + key % 59) * _DAY
                os.utime(path, (stamp, stamp))
            offset += count
    return home


def _count(home, shape):
    return [sum(sum(1 for name in os.listdir(folder) if name.endswith('.transition.lock'))
                for pair in _directories(owner, scopes) for folder in pair)
            for owner, (scopes, _) in zip(_owner_roots(home), shape, strict=True)]


def _controller(home):
    agent = SimpleNamespace(home_paths=home,
                            config=SimpleNamespace(owner_maintenance_scan_interval_seconds=60,
                                                   owner_agent_pool_max_agents=64))
    controller = _GatewayOwnerMaintenanceController(SimpleNamespace(agent=agent))
    controller._startup_started_at -= STARTUP_GRACE_WINDOW_SECONDS + 1
    return controller


def _lock(path, stamp=_NOW - 2 * _DAY):
    path.touch()
    os.utime(path, (stamp, stamp))
    return path


def _gc(store, folder, *, budget, cursor=None, run_write=None, deadline=None):
    return store.gc_stale_ledger_records(
        now=_NOW,
        cursor=cursor or {'phase': 'locks', 'lock_index': store.storage.lock_sidecar_dirs().index(folder)},
        max_items=budget, run_write=run_write, deadline=deadline,
    )


@pytest.mark.parametrize('kind', _DIRS)
def test_dense_lock_page_uses_one_pinned_parent_for_many_candidates(tmp_path, monkeypatch, kind):
    store = ConversationStore(tmp_path / 'conversations', initialize=False)
    directory = store.storage.root / kind
    directory.mkdir(parents=True)
    for n in range(89):
        stem = f'gwreq-msg-{n:032x}' if kind == 'tasks' else f'{n:064x}'
        _lock(directory / f'.{stem}.transition.lock')
    opened = []
    real_open = directory_paging.open_directory_beneath

    def observe(root, parts, **options):
        if Path(root).joinpath(*parts) == directory:
            opened.append(True)
        return real_open(root, parts, **options)

    monkeypatch.setattr(directory_paging, 'open_directory_beneath', observe)
    report = _gc(store, directory, budget=64)
    assert report['items'] == report['cleaned_orphan_locks'] == 64
    assert len(os.listdir(directory)) == 25
    assert 1 <= len(opened) <= 2, 'reopening the directory for every lock exhausts the real time budget'


def test_age_busy_pair_links_and_nonlock_survive_the_real_lock_phase(tmp_path):
    pytest.importorskip('fcntl')
    store = ConversationStore(tmp_path / 'conversations', initialize=False)
    directory = store.storage.tasks_dir
    directory.mkdir(parents=True)

    def task(n, stamp=_NOW - 2 * _DAY):
        return _lock(directory / f'.gwreq-msg-{n:032x}.transition.lock', stamp)

    new, busy, paired, hard = task(0, _NOW - _DAY + 1), task(1), task(2), task(3)
    data = paired.with_suffix('')
    data.write_bytes(b'companion')
    alias = directory / 'other-link'
    os.link(hard, alias)
    ordinary = directory / 'notes.txt'
    ordinary.write_bytes(b'unchanged')
    link = directory / ('.gwreq-msg-' + 'c' * 32 + '.transition.lock')
    link.symlink_to(ordinary)
    old = task(4)
    before = {p: (p.lstat().st_dev, p.lstat().st_ino) for p in (new, busy, paired, data, hard, alias, ordinary, link)}
    command = ("import fcntl,sys; h=open(sys.argv[1],'rb+'); fcntl.flock(h,fcntl.LOCK_EX);"
               "print('held',flush=True); sys.stdin.buffer.read(1)")
    with subprocess.Popen([sys.executable, '-c', command, str(busy)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as child:
        try:
            assert child.stdout.readline() == b'held\n'
            report = _gc(store, directory, budget=128)
        finally:
            child.stdin.close()
            child.wait(timeout=10)
    assert report['cleaned_orphan_locks'] == 1 and not old.exists()
    assert all((p.lstat().st_dev, p.lstat().st_ino) == identity for p, identity in before.items())
    assert ordinary.read_bytes() == b'unchanged' and data.read_bytes() == b'companion' and link.is_symlink()


def test_cursor_continues_in_a_fresh_process_between_pages(tmp_path):
    store = ConversationStore(tmp_path / 'conversations', initialize=False)
    directory = store.storage.tasks_dir
    directory.mkdir(parents=True)
    for n in range(237):
        _lock(directory / f'.srun_{n:032x}.transition.lock')
    # The first worker exits immediately after publishing its exact page; the new
    # worker has no old FD, stream or Python object from its predecessor.
    script = """
import json,os,sys
from pathlib import Path
from agent_py_agent.agent.conversation.store import ConversationStore
store=ConversationStore(Path(sys.argv[1]),initialize=False)
r=store.gc_stale_ledger_records(now=float(sys.argv[2]),cursor=json.loads(sys.argv[3]),max_items=int(sys.argv[4]))
print(json.dumps(r),flush=True)
os._exit(0)
"""
    cursor = {'phase': 'locks', 'lock_index': store.storage.lock_sidecar_dirs().index(directory)}
    deleted = 0
    for _ in range(10):
        done = subprocess.run([sys.executable, '-X', 'gil=0', '-c', script, str(store.storage.root), str(_NOW),
                               json.dumps(cursor), '73'], cwd=Path(__file__).resolve().parents[2],
                              capture_output=True, check=True, text=True, timeout=90)
        result = json.loads(done.stdout)
        deleted += result['cleaned_orphan_locks']
        assert result['items'] <= 73
        assert deleted + len(os.listdir(directory)) == 237
        cursor = result['cursor']
        if deleted == 237:
            break
    assert deleted == 237


def test_controller_finds_unopened_scopes_in_both_channels_after_restart(tmp_path):
    shape = ((5, 350), (3, 120))
    home = _seed(tmp_path, shape)
    controller = _controller(home)
    restart = False
    for tick in range(1, 121):
        controller.tick(now=_NOW + tick * 60)
        stock = _count(home, shape)
        if not restart and 0 < stock[0] < shape[0][1]:
            marker = json.loads((home.owner_data_dir / 'maintenance.json').read_bytes())
            cursor = marker['storage_maintenance']['cursors']['conversation_ledgers']
            assert cursor['discovery'] == 'workspaces'
            controller = _controller(home)
            restart = True
        if not any(stock):
            break
    assert restart and stock == [0, 0]


def test_other_lock_families_are_not_old_turns(tmp_path):
    store = ConversationStore(tmp_path / 'conversations', initialize=False)
    for folder in (store.storage.tasks_dir, store.storage.guidance_turn_index_dir):
        folder.mkdir(parents=True)
        # These are not task-transition or turn-digest sidecars.
        unrelated = [_lock(folder / 'unregistered.lock'), _lock(folder / '.named.synthetic.lock')]
        if folder == store.storage.guidance_turn_index_dir:
            unrelated.append(_lock(folder / '.not-a-turn-digest.transition.lock'))
        _gc(store, folder, budget=128)
        assert all(path.is_file() for path in unrelated)


def test_an_interrupted_page_neither_discards_its_tail_nor_overshoots_the_budget(tmp_path, monkeypatch):
    from agent_py_agent.agent.common import bounded_walk
    from agent_py_agent.agent.conversation import ledger_gc

    store = ConversationStore(tmp_path / 'conversations', initialize=False)
    folder = store.storage.tasks_dir
    folder.mkdir(parents=True)
    for n in range(71):
        _lock(folder / f'.srun_{n:032x}.transition.lock')
    current = [1.]
    clock = SimpleNamespace(monotonic=lambda: current[0])
    monkeypatch.setattr(ledger_gc, 'time', clock)
    monkeypatch.setattr(bounded_walk, 'time', clock)

    def commit(operation):
        count = operation()
        current[0] += 1
        return count

    first = _gc(store, folder, budget=64, run_write=commit, deadline=6.)
    assert first['items'] == first['cleaned_orphan_locks'] == 5 and not first['complete']
    second = _gc(store, folder, budget=64, cursor=json.loads(json.dumps(first['cursor'])),
                 run_write=commit, deadline=100.)
    assert second['items'] == second['cleaned_orphan_locks'] == 64
    assert len(os.listdir(folder)) == 2


def test_owner_lane_reports_only_physically_removed_sidecars(tmp_path):
    from agent_py_agent.agent.conversation.store_ledger_retention import (
        maintain_conversation_ledgers_lane,
    )
    from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest

    home = ensure_my_agent_home(tmp_path)
    directory = next(_directories(home.owner_home_dir, 1))[0]
    directory.mkdir(parents=True)
    for n in range(11):
        _lock(directory / f'.gwreq-msg-{n:032x}.transition.lock')
    store = ConversationStore(directory.parent, initialize=False)
    cursor = {'version': 2, 'discovery': 'workspaces', 'workspace': 'cold-000', 'stage': 'gc',
              'inner': {'phase': 'locks', 'lock_index': store.storage.lock_sidecar_dirs().index(directory)}}
    request = StorageLaneRequest('conversation_ledgers', home, _NOW, cursor,
                                 StorageLaneBudget(7, 1 << 20, None), False, False, None, None)
    report = maintain_conversation_ledgers_lane(request)
    assert report['deleted_items'] == 11 - len(os.listdir(directory)) > 0
    assert 0 < report['items'] <= 7 and not report['complete']


def test_owner_write_refusal_is_not_a_completed_lock_page(tmp_path):
    store = ConversationStore(tmp_path / 'conversations', initialize=False)
    folder = store.storage.tasks_dir
    folder.mkdir(parents=True)
    old = _lock(folder / ('.srun_' + 'a'*32 + '.transition.lock'))

    def refuse(operation):
        raise ValueError('synthetic owner write refusal')

    with pytest.raises(ValueError, match='synthetic owner write refusal'):
        _gc(store, folder, budget=16, run_write=refuse)
    assert old.exists()


def test_one_native_directory_pass_never_certifies_remaining_old_stock(tmp_path):
    store = ConversationStore(tmp_path / 'conversations', initialize=False)
    folder = store.storage.tasks_dir
    folder.mkdir(parents=True)
    for n in range(823):
        _lock(folder / f'.gwreq-msg-{n:032x}.transition.lock')
    target = store.storage.lock_sidecar_dirs().index(folder)
    cursor = {'phase': 'locks', 'lock_index': target}
    for _ in range(250):
        page = _gc(store, folder, budget=19, cursor=cursor)
        assert page['items'] <= 19
        cursor = json.loads(json.dumps(page['cursor']))
        if cursor.get('phase') != 'locks' or cursor.get('lock_index') != target:
            break
    else:
        pytest.fail('bounded lock pass did not finish')
    assert os.listdir(folder) == [], 'directory was certified with physical old stock still in place'


def test_changed_directory_offsets_are_hints_not_proof_of_completion(tmp_path):
    from agent_py_agent.agent.common import bounded_walk
    from agent_py_agent.agent.gateway_parts.io import _cleanup_orphan_lock_at

    folder = tmp_path / 'tasks'
    folder.mkdir()
    for n in range(101):
        _lock(folder / f'.gwreq-msg-{n:032x}.transition.lock')

    # A valid enumerator contract: offsets index a view of the current names.
    # Without mutation every name is observed once. Removing entries before
    # reopening can shift an untouched suffix to the left of the saved offset.
    class CurrentNames:
        def __init__(self, fd):
            self.index = os.lseek(fd, 0, os.SEEK_CUR)
            self.names = sorted(os.listdir(folder))

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def __next__(self):
            if self.index >= len(self.names):
                raise StopIteration
            name = self.names[self.index]
            self.index += 1
            return SimpleNamespace(name=name)

        def checkpoint(self):
            return {'offset': self.index}

    def scan(visit):
        cursor = {}
        observed = []
        for _ in range(80):
            names, cursor, complete = bounded_walk.directory_page(
                tmp_path, ('tasks',), cursor, 7, scandir=CurrentNames, visit=visit)
            assert len(names) <= 7
            observed.extend(names)
            if complete:
                return observed
        pytest.fail('bounded scanner did not converge')

    assert len(set(scan(lambda fd, name: False))) == 101
    scan(lambda fd, name: _cleanup_orphan_lock_at(fd, name, current=_NOW))
    assert os.listdir(folder) == [], 'an EOF after deleting from an indexed view is not coverage'
