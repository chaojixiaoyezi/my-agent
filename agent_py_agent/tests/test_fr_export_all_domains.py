"""Offline rollback only: isolated toy owners, fake service inventory, exact Git release readers."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.user_space import fr_domain_registry as catalog
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space import storage_handoff as batch
from agent_py_agent.agent.user_space.owner_state_rows import FileRows
from agent_py_agent.tests import test_storage_wiring as wiring

MODULE = 'agent_py_agent.agent.user_space.fr_export'
NAME = 'toy_export'
RELEASES = ('155d6e71a514093a82a6c9c988487b53176a606f', '1c0e8c325dd6332915bf5089c6e300bef8e35d44')
DIRECTORY = 'memory_archive/snapshots/context_bundles/2026-01-02'
KEYS = ('first', 'second', 'latest_context_bundle')
MTIME = 1767312000123456000
OLD_READER = """
from pathlib import Path
def verify(old, arguments):
    root = Path(arguments['dir'])
    return all(old._read_bundle_report(root / (key + '.json')).payload == doc
               for key, doc in arguments['expected'].items())
"""


def _api():
    assert find_spec(MODULE) is not None, 'no file-reduction rollback participant on this revision'
    return import_module(MODULE)


def _sql(root, sql, args=()):
    with closing(sqlite3.connect((root / 'owner_state.sqlite3').as_uri() + '?mode=ro', uri=True)) as db:
        return db.execute(sql, args).fetchall()


def _run(capsys):
    code = wiring.main(['storage', 'export-back', '--all', '--json'])
    return code, [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def _repo(root, domain=NAME):
    return FileRows.open(root, workspace='synthetic-workspace', incarnation='incarnation-one', domain=domain)


def _put(rows, key, value):
    token = rows.prepare(key, expected_rev=0, value=value, source_signature=b'toy-source', ready=True)
    assert rows.commit(token, ready=True) == 1


@pytest.fixture
def toy(tmp_path, monkeypatch):
    api = _api()
    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    ctx.roots = [ctx.home / 'owners' / key for key in (wiring.LOCAL, wiring.USER)]
    for owner in (wiring.LOCAL, wiring.USER):
        wiring.seed(ctx.home, owner, None)
    wiring.finish(ctx)
    ctx.events.clear()
    ctx.probes = []
    ctx.reader_ok = True
    domain = replace(catalog.DOMAINS['d_bundle'], name=NAME, export_after=(), export_order=('leaf', 'head'))
    monkeypatch.setattr(catalog, 'DOMAINS', catalog._registry((*catalog.DOMAINS.values(), domain)))
    for root in ctx.roots:
        (root / DIRECTORY).mkdir(mode=0o700, parents=True)
        rows = _repo(root)
        for i, key in enumerate(KEYS):
            _put(rows, key, json.dumps({'value': i + 1, 'subject': root.name}).encode())

    def body(source, item):
        return _repo(source.root).get(Path(item.relative).stem).value

    def page(source, stage, cursor):
        # The adapter yields metadata before installation, one file per page.
        names = KEYS[:2] if stage == 'leaf' else KEYS[2:]
        key = names[cursor]
        value = _repo(source.root).get(key).value
        output = api.Output(f'{DIRECTORY}/{key}.json', len(value), hashlib.sha256(value).hexdigest(), MTIME)
        return api.Page((output,), cursor + 1 if cursor + 1 < len(names) else None)

    def readback_inputs(source, release):
        assert release in RELEASES and source.watermark.domain == NAME
        assert _sql(source.root, 'SELECT DISTINCT state FROM meta') == [('exported',)]
        ctx.probes.append((source.root.name, release))
        expected = {key: {'value': i + 1, 'subject': source.root.name} for i, key in enumerate(KEYS)}
        if not ctx.reader_ok:  # An actual old reader in the exact child tree must reject this expected record.
            expected[KEYS[0]] = {'different': True}
        return {'dir': str(source.root / DIRECTORY), 'expected': expected}

    probe = api.Probe('agent/user_space/context_bundle_artifacts.py', OLD_READER)
    ctx.adapter = api.Exporter('toy-v1', page, body, api.OldReader(probe, probe, readback_inputs))
    ctx.api = api
    monkeypatch.setattr(api, 'EXPORTERS', api.registry(((NAME, ctx.adapter),)))
    return ctx


def _targets(root):
    return tuple(root / DIRECTORY / (key + '.json') for key in KEYS)


def _untouched(ctx):
    assert all(not file.exists() for root in ctx.roots for file in _targets(root))
    assert all(wiring.markers(root)[0] == '3' for root in ctx.roots)
    assert not control.pending(ctx.home)


def test_an_old_copy_of_the_creation_guards_does_not_stop_the_way_back(toy, capsys):
    """Releases up to 20261222 copied the generations of the guard files here. Nobody keeps the copy up to date any more, the old version reads the files."""
    for root in toy.roots:
        _put(_repo(root, 'w_root_lock'), '["workspace_epoch"]', b'{"workspace_generation":[1,2,3,4]}')
    rc, events = _run(capsys)
    assert (rc, events[-1]['step']) == (0, 'handoff'), events[-1]
    assert all(file.is_file() for root in toy.roots for file in _targets(root))


def test_cli_publishes_leaves_before_heads_and_reads_old_tree_on_both_channels(toy, monkeypatch, capsys):
    api = toy.api
    published = []
    original = api.install_output

    def install(source, *args, **kwargs):
        item = args[0]
        if item.relative.endswith('/latest_context_bundle.json'):
            assert all(file.is_file() for root in toy.roots for file in _targets(root)[:2])
        result = original(source, *args, **kwargs)
        published.append((source.root, Path(item.relative).stem))
        return result

    monkeypatch.setattr(api, 'install_output', install)
    rc, events = _run(capsys)
    assert (rc, events[-1]['step']) == (0, 'handoff'), events[-1]
    assert set(toy.probes) == {
        (root.name, release) for root in toy.roots for release in RELEASES}
    for root in toy.roots:
        assert [name for where, name in published if where == root] == list(KEYS)
        for i, file in enumerate(_targets(root)):
            assert json.loads(file.read_bytes()) == {'value': i + 1, 'subject': root.name}
            assert file.stat().st_mtime_ns == MTIME
        assert _sql(root, "SELECT count(*) FROM fr_watermark WHERE kind='export'") == [(1,)]
        assert _sql(root, "SELECT count(*) FROM fr_intent WHERE phase='done'")[0][0] >= len(KEYS)
    assert control.pending(toy.home) is False


def test_missing_exporter_on_later_owner_refuses_before_outputs_or_freeze(toy, capsys):
    _put(_repo(toy.roots[-1], 'f_fact'), 'pending', b'one')
    rc, lines = _run(capsys)
    assert (rc, lines[-1]['code'], lines[-1]['domain']) == (1, 'EXPORT_DOMAIN_UNREGISTERED', 'f_fact')
    assert not toy.events
    _untouched(toy)


def test_registered_old_writer_only_prepares(toy, capsys):
    toy.result = wiring.fence.FenceResult('old_runtime_alive', old=(
        wiring.fence.RuntimeProcess(607, 1, Path('old-toy'), 'old_runtime', 'exec_path'),))
    rc, lines = _run(capsys)
    assert rc == 1 and lines[-1]['code'] == 'OWNER_STATE_EXPORT_FENCE_UNCERTAIN'
    assert 'fast_stop' not in toy.events
    _untouched(toy)


def test_capacity_charged_to_output_device_before_any_publication(toy, monkeypatch, capsys):
    # Only the toy output directories occupy the low-space synthetic device.
    monkeypatch.setattr(batch, '_capacity_device',
                        lambda p: 2 if p.name == '2026-01-02' else 1)
    monkeypatch.setattr(batch, '_capacity_statvfs', lambda p: SimpleNamespace(
        f_bsize=4096, f_frsize=4096, f_bavail=1 if p.name == '2026-01-02' else 2**27, f_favail=2**27))
    rc, lines = _run(capsys)
    assert rc == 1 and lines[-1]['code'] == 'capacity_insufficient'
    assert not toy.events
    _untouched(toy)


@pytest.mark.parametrize('boundary', ('before_first', 'after_first', 'after_all_outputs'))
def test_interruption_keeps_generation_and_resumes_same_inode_bytes(toy, capsys, monkeypatch, boundary):
    original = toy.api.install_output
    counter = 0

    def interrupt(source, item, *args, **kwargs):
        nonlocal counter
        if boundary == 'before_first' and counter == 0:
            raise InterruptedError('toy interruption')
        result = original(source, item, *args, **kwargs)
        counter += 1
        if counter == (1 if boundary == 'after_first' else 6):
            raise InterruptedError('toy interruption')
        return result

    with monkeypatch.context() as patch:
        patch.setattr(toy.api, 'install_output', interrupt)
        rc, _ = _run(capsys)
    assert rc == 1 and control.pending(toy.home)
    assert all(wiring.markers(root)[0] == '3' for root in toy.roots)
    prior = {p: (p.stat().st_ino, p.read_bytes()) for root in toy.roots for p in _targets(root) if p.is_file()}
    rc, lines = _run(capsys)
    assert (rc, lines[-1]['step']) == (0, 'handoff'), lines[-1]
    assert all(prior[p] == (p.stat().st_ino, p.read_bytes()) for p in prior)
    assert all(sorted(p.name for p in (root / DIRECTORY).iterdir()) == sorted(p.name for p in _targets(root))
               for root in toy.roots)


def test_different_existing_bytes_are_preserved_and_conflict_is_durable(toy, capsys):
    old = _targets(toy.roots[0])[0]
    old.write_bytes(b'other bytes')
    old.chmod(0o600)
    before = old.stat()
    for _ in range(2):
        rc, lines = _run(capsys)
        assert (rc, lines[-1]['code'], lines[-1]['domain']) == (1, 'EXPORT_DOMAIN_CONFLICT', NAME)
        assert old.read_bytes() == b'other bytes' and old.stat().st_ino == before.st_ino
        assert control.pending(toy.home) and wiring.markers(toy.roots[0])[0] == '3'
    assert _sql(toy.roots[0], "SELECT count(*) FROM fr_intent WHERE instr(payload, 'conflict')>0")[0][0] > 0


def test_refused_old_reader_never_lowers_or_hands_off(toy, capsys):
    toy.reader_ok = False
    rc, lines = _run(capsys)
    assert (rc, lines[-1]['code'], lines[-1]['domain']) == (1, 'EXPORT_DOMAIN_READBACK', NAME)
    assert all(wiring.markers(root)[0] == '3' for root in toy.roots)
    assert control.pending(toy.home)


def _installed(toy, monkeypatch, tmp_path):
    """像安装好的包那样：程序旁边没有 Git 历史，也没有源码。"""
    monkeypatch.setattr(import_module(MODULE + '_old'), '_CHECKOUT', tmp_path / 'site-packages')


def test_an_installed_package_hands_off_after_comparing_every_byte(toy, capsys, monkeypatch, tmp_path):
    # 以前安装包一律以 EXPORT_READBACK_SOURCE_MISSING 拒绝：运行记录打包后（约一小时）就退不回 1208。
    _installed(toy, monkeypatch, tmp_path)
    rc, lines = _run(capsys)
    assert (rc, lines[-1]['step']) == (0, 'handoff'), lines[-1]
    assert toy.probes == [] and not control.pending(toy.home)
    for root in toy.roots:
        assert [json.loads(p.read_bytes()) for p in _targets(root)] == [
            {'value': i + 1, 'subject': root.name} for i in range(len(KEYS))]
        assert all(p.stat().st_mtime_ns == MTIME for p in _targets(root))


def test_an_installed_package_still_refuses_a_file_that_differs(toy, capsys, monkeypatch, tmp_path):
    _installed(toy, monkeypatch, tmp_path)
    verify, target = toy.api._verify, _targets(toy.roots[0])[1]

    def changed_meanwhile(*args):
        target.write_bytes(b'{"value": 2, "subject": "somebody else"}')
        return verify(*args)
    monkeypatch.setattr(toy.api, '_verify', changed_meanwhile)
    rc, lines = _run(capsys)
    assert (rc, lines[-1]['code'], lines[-1]['domain']) == (1, 'EXPORT_DOMAIN_CONFLICT', NAME)
    assert control.pending(toy.home) and all(wiring.markers(root)[0] == '3' for root in toy.roots)


def test_default_registry_refuses_committed_rows_without_an_exporter(tmp_path, monkeypatch, capsys):
    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    wiring.seed(ctx.home, wiring.LOCAL, None)
    wiring.finish(ctx)
    root = ctx.home / 'owners' / wiring.LOCAL
    _put(_repo(root, 'f_fact'), 'pending', b'synthetic')
    ctx.events.clear()
    rc, lines = _run(capsys)
    assert rc == 1, 'legacy-only rollback wrongly handed off a home with an unexported file domain'
    assert (lines[-1]['code'], lines[-1]['domain']) == ('EXPORT_DOMAIN_UNREGISTERED', 'f_fact')
    assert 'fast_stop' not in ctx.events and wiring.markers(root)[0] == '3'


def test_unregistered_day_locator_is_not_mistaken_for_unpublished_physical_tail(tmp_path, monkeypatch, capsys):
    from agent_py_agent.agent.user_space import owner_state as k0

    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    wiring.seed(ctx.home, wiring.LOCAL, None)
    wiring.finish(ctx)
    root = ctx.home / 'owners' / wiring.LOCAL
    repo = _repo(root, 'f_fact')
    prepared = repo.prepare('day', expected_rev=0, value=b'old', source_signature=b'synthetic', ready=True)
    assert repo.discard(prepared, ready=True)
    with k0._owner(root) as owner, k0._state(owner, k0._read_ticket(owner), write=True) as (db, _):
        (ns,), = db.execute('SELECT id FROM fr_namespace')
        db.execute('INSERT INTO fr_segment VALUES(?,?,?,?,?,?,?,?)', (ns, 'day', 1, 0, 'toy-volume', 0, 4, 'a'*64))
    ctx.events.clear()
    rc, lines = _run(capsys)
    assert rc == 1 and lines[-1]['code'] == 'EXPORT_DOMAIN_UNREGISTERED' and lines[-1]['domain'] == 'f_fact'
    assert not ctx.events and not control.pending(ctx.home)


def test_unregistered_temp_is_kept_next_slot_completes(toy, monkeypatch, capsys):
    original = toy.api.journal.put_intent
    def lose_stamp(source, key, before, after):
        if key.startswith('file/') and after[0] == 'applied':
            raise OSError('synthetic interrupted registration')
        return original(source, key, before, after)
    with monkeypatch.context() as patch:
        patch.setattr(toy.api.journal, 'put_intent', lose_stamp)
        assert _run(capsys)[0] == 1
    leftovers = {p: (p.stat().st_ino, p.read_bytes()) for r in toy.roots for p in (r / DIRECTORY).glob('.export-*')}
    assert len(leftovers) == 1 and control.pending(toy.home)
    rc, lines = _run(capsys)
    assert rc == 0 and lines[-1]['message'].find('1 个未登记') != -1, lines[-1]
    assert all((p.stat().st_ino, p.read_bytes()) == x for p, x in leftovers.items())
    assert all(p.is_file() for root in toy.roots for p in _targets(root))


def test_registry_order_includes_transitive_inactive_predecessors():
    api = _api()
    names = [d.name for d in api.order()]
    assert set(names) == set(catalog.DOMAINS)
    assert all(names.index(prev) < names.index(d.name) for d in catalog.DOMAINS.values() for prev in d.export_after)


def test_capacity_proof_is_bound_to_the_exact_stopped_manifest(toy, capsys, monkeypatch):
    original = toy.api.export_domains
    def stale(specs, fence, summary=None, *, capacity=None, **kw):
        assert capacity
        return original(specs, fence, summary, capacity=dict.fromkeys(capacity, '0' * 64), **kw)
    monkeypatch.setattr(toy.api, 'export_domains', stale)
    rc, lines = _run(capsys)
    assert rc == 1 and lines[-1]['code'] == 'EXPORT_DOMAIN_CAPACITY_CHANGED'
    assert control.pending(toy.home)
    assert all(not p.exists() for r in toy.roots for p in _targets(r))
    assert all(_sql(r, 'SELECT count(*) FROM fr_watermark') == [(0,)] for r in toy.roots)


def test_frozen_namespace_rejects_a_new_write_without_discarding_original_rows(toy, capsys, monkeypatch):
    from agent_py_agent.agent.user_space import owner_state as k0
    def interrupt(*a, **kw):
        raise InterruptedError('synthetic stopped before first page')
    monkeypatch.setattr(toy.api, 'install_output', interrupt)
    rc, _ = _run(capsys)
    assert rc == 1 and control.pending(toy.home)
    for root in toy.roots:
        rows = _repo(root)
        with pytest.raises(k0.OwnerStateError, match='OWNER_STATE_EXPORT_PENDING'):
            _put(rows, 'new', b'not-published')
        assert json.loads(rows.get(KEYS[0]).value) == {'value': 1, 'subject': root.name}
        assert not any(p.exists() for p in _targets(root))


def test_failed_exact_reader_probe_never_uses_a_current_tree_fallback(toy, capsys, monkeypatch):
    def missing(*a, **kw):
        raise FileNotFoundError('no frozen previous release')
    monkeypatch.setattr(toy.api.FrozenReaders, '_tree', missing)
    rc, lines = _run(capsys)
    assert rc == 1 and lines[-1]['code'] == 'EXPORT_DOMAIN_READBACK'
    assert control.pending(toy.home) and all(wiring.markers(root)[0] == '3' for root in toy.roots)


def test_legacy_k0_target_is_not_available_to_a_generic_exporter(toy, capsys, monkeypatch):
    def overlap(source, stage, cursor):
        return toy.api.Page((toy.api.Output('toy.json', 0, hashlib.sha256(b'').hexdigest()),), None)
    adapter = replace(toy.adapter, page=overlap)
    monkeypatch.setattr(toy.api, 'EXPORTERS', toy.api.registry(((NAME, adapter),)))
    rc, lines = _run(capsys)
    assert rc == 1 and lines[-1]['code'] == 'EXPORT_DOMAIN_OVERLAP'
    _untouched(toy)


class _ReusedNumbers:
    """文件系统把换下来的库文件的编号，发给下一次退回时新建的副本。"""

    def __init__(self, kept):
        self.kept, self.files = kept, {}

    def __getattr__(self, name):
        return getattr(os, name)

    def replace(self, new, current, *, src_dir_fd, dst_dir_fd):
        old = self.kept / str(os.fstat(dst_dir_fd).st_ino)
        os.rename(current, old, src_dir_fd=dst_dir_fd)
        self.files[os.fstat(dst_dir_fd).st_ino] = old
        os.rename(new, current, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    def open(self, name, flags, mode=0o777, *, dir_fd):
        old = self.files.pop(os.fstat(dir_fd).st_ino, None) if flags & os.O_CREAT else None
        if old is not None:
            os.truncate(old, 0)
            os.rename(old, name, dst_dir_fd=dir_fd)
            flags &= ~(os.O_CREAT | os.O_EXCL)
        return os.open(name, flags, mode, dir_fd=dir_fd)


def test_a_file_number_used_before_does_not_refuse_the_second_rollback(toy, tmp_path, monkeypatch, capsys):
    from agent_py_agent.agent.user_space import storage_activation, storage_rebind

    (tmp_path / 'kept').mkdir()
    numbers = _ReusedNumbers(tmp_path / 'kept')
    monkeypatch.setattr(storage_rebind, 'os', numbers)
    assert _run(capsys)[0] == 0 and len(numbers.files) == len(toy.roots)
    toy.runner = storage_activation.Activation(toy.home)
    wiring.finish(toy)  # 又更新到新版，再退回第二次。
    rc, lines = _run(capsys)
    assert (rc, lines[-1]['step']) == (0, 'handoff'), lines[-1]
    assert control.pending(toy.home) is False
    assert not [p for root in toy.roots for p in root.iterdir() if p.name.startswith('.export-owner-')]
