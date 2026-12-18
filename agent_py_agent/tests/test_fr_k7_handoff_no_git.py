"""No-Git component proof on real generated files; no installed identity or stopped-service evidence."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tarfile
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryFile

import pytest

from agent_py_agent.agent.user_space import fr_export_state as journal
from agent_py_agent.tests.test_fr_k7_export_contract import DOMAIN, ROOTS, _guards
from agent_py_agent.tests.test_fr_k7_export_contract import sample as sample

_REPO = Path(__file__).resolve().parents[2]
_PATHS = ('agent_py_agent/__init__.py', 'agent_py_agent/agent', 'agent_py_agent/cli',
          'agent_py_agent/config', 'agent_py_agent/vendor')
_RELEASES = ('155d6e71a514093a82a6c9c988487b53176a606f', '1c0e8c325dd6332915bf5089c6e300bef8e35d44')


def _archive(target, revision, *, exact):
    target.mkdir(mode=0o700)
    with TemporaryFile() as bundle:
        subprocess.run(['git', '-c', 'protocol.allow=never', 'archive', '--format=tar', revision, *_PATHS],
                       cwd=_REPO, stdout=bundle, check=True, env={**os.environ, 'GIT_NO_LAZY_FETCH': '1'})
        bundle.seek(0)
        with tarfile.open(fileobj=bundle, mode='r:') as tar:
            if exact:
                assert tar.pax_headers.get('comment') == revision
            tar.extractall(target, filter='data')
    assert not (target / '.git').exists()
    return target


@pytest.fixture(scope='module')
def installed_like(tmp_path_factory):
    if not (_REPO / '.git').exists():  # The whole pytest file can also run directly from a release archive.
        return _REPO
    # Use the staged tree during pre-commit RED/GREEN and HEAD on a clean checkout. Also retain local
    # unstaged edits to these tracked modules when a developer runs this before staging them.
    tree = subprocess.check_output(['git', 'write-tree'], cwd=_REPO, text=True).strip()
    target = _archive(tmp_path_factory.mktemp('current') / 'src', tree, exact=False)
    for raw in subprocess.check_output(['git', 'diff-files', '--name-only', '-z', '--', *_PATHS], cwd=_REPO).split(b'\0'):
        if raw:
            path = Path(os.fsdecode(raw))
            if (_REPO / path).is_file():
                (target / path).write_bytes((_REPO / path).read_bytes())
            elif (target / path).is_file():
                (target / path).unlink()
    return target


def _child(tree, driver, *args):
    header = """
import json, sys
from pathlib import Path
import agent_py_agent
assert Path(agent_py_agent.__file__).resolve() == Path.cwd() / 'agent_py_agent/__init__.py'
assert not (Path.cwd() / '.git').exists()
"""
    run = subprocess.run([sys.executable, '-B', '-X', 'gil=0', '-c', header + driver, *map(str, args)],
                         cwd=tree, env={**os.environ, 'PYTHONPATH': str(tree)}, capture_output=True,
                         text=True, timeout=90)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


_OBSERVE = """
import sqlite3
from agent_py_agent.agent.user_space import fr_export as export, fr_export_k7 as k7, fr_export_state as journal
root, database, owner, epoch = sys.argv[1:]
db = sqlite3.connect(Path(database).as_uri() + '?mode=ro', uri=True)
try:
    (mark, active), = export.collect(db, owner, epoch)
    source, stages = export.inventory(export.Source(Path(root), mark), set(), db=db)
    assert active and stages == ()
    # This is the same registered post-freeze file verification used before the journal writer.
    # No fake fence, admission, install, or signed completion record is supplied.
    with export.FrozenReaders() as readers:
        plans = [k7.inspect(db, source, readers=readers) for _ in range(2)]
        assert not readers.trees and readers.scratch is None
    assert plans == [source.plan] * 2
    assert db.total_changes == 0
except journal.Refusal as exc:
    print(json.dumps([exc.code, exc.domain]))
else:
    print(json.dumps(['observed', source.plan]))
finally:
    db.close()
"""

_OLD = """
from agent_py_agent.agent.subagents import coordination as old
workspace, expected = Path(sys.argv[1]), json.loads(sys.argv[2])
assert Path(old.__file__).resolve() == Path.cwd() / 'agent_py_agent/agent/subagents/coordination.py'
for anchor, stamp, exclusive, locked in expected:
    generation = old.creation_generation(workspace, root_id=anchor)
    assert generation[1] == (tuple(stamp) if stamp is not None else None)
    path = old._root_guard_path(workspace, anchor) if anchor else old._guard_path(workspace)
    lock = old._guard_stamp(path.with_suffix('.lock') if anchor else path.with_name(path.name + '.lock'))
    assert (lock[0] if lock is not None else None) == locked
    observed = generation[2] if anchor else old._guard_stamp(path.with_name('.creation-exclusive-generation.lock'))
    assert observed == (tuple(exclusive) if exclusive is not None else None)
    if anchor:
        assert old.creation_root_sidecars_exist(workspace, anchor) == (stamp is not None or locked is not None)
print(json.dumps(len(expected)))
"""


def _observe(sample, tmp_path, installed_like):
    db_file = tmp_path / 'detached-fixture.sqlite3'  # Not a product journal or runtime.
    with closing(sqlite3.connect(db_file)) as dest:
        sample.db.backup(dest)
    return _child(installed_like, _OBSERVE, sample.root, db_file, sample.ns.owner, sample.ns.epoch)


def test_original_files_are_verified_twice_without_old_code(sample, tmp_path, installed_like):
    before = _guards(sample.workspace)
    status, _plan = _observe(sample, tmp_path, installed_like)
    assert status == 'observed'
    assert before == _guards(sample.workspace)


@pytest.fixture(scope='module')
def old_trees(tmp_path_factory):
    if not (_REPO / '.git').exists():
        pytest.skip('independent exact reader sources need a local Git checkout; run this whole file there too')
    root = tmp_path_factory.mktemp('test-only-pinned-readers')
    return tuple(_archive(root / r, r, exact=True) for r in _RELEASES)


def test_two_exact_originals_read_the_same_files_after_current_observation(sample, tmp_path, installed_like, old_trees):
    from agent_py_agent.agent.user_space import fr_export_k7 as k7

    original = _guards(sample.workspace)
    assert _observe(sample, tmp_path, installed_like)[0] == 'observed'
    expected = [row for page in k7.pages(sample.db, sample.source()) for row in page.rows]
    assert {r[0] for r in expected} == {'', *ROOTS}
    for tree in old_trees:
        assert _child(tree, _OLD, sample.workspace, json.dumps(expected)) == len(expected)
    assert original == _guards(sample.workspace)


def test_mismatch_still_refuses_without_repair(sample, tmp_path, installed_like):
    from agent_py_agent.agent.subagents import coordination

    # An ordinary new generation is not evidence for yesterday's detached mirror.
    with coordination.subagent_root_creation_guard(sample.workspace, ROOTS[1]):
        coordination.note_creation_commit(sample.workspace)
    before = _guards(sample.workspace)
    assert _observe(sample, tmp_path, installed_like) == ['EXPORT_DOMAIN_K7_MIRROR_MISMATCH', DOMAIN]
    assert before == _guards(sample.workspace)


_WRITER = """
from types import SimpleNamespace
from agent_py_agent.agent.user_space import fr_domain_registry as catalog, fr_export as exp, fr_export_state as journal
from agent_py_agent.cli import storage_export as cli
release = sys.argv[1]
domain = catalog.DOMAINS['d_bundle']
probe = exp.Probe('agent/user_space/context_bundle_artifacts.py', 'def verify(old, args): return bool(args)')
writer = exp.Exporter('fixture-publisher', lambda *args: exp.Page((), None), lambda *args: b'',
                      exp.OldReader(probe, probe, lambda *_: {'expected': 'synthetic'}))
registered = exp.registry(((domain.name, writer),))[domain.name]
# This is the independent reader phase only. No bytes, install, journal, or service-stop authority are simulated.
source = SimpleNamespace(watermark=SimpleNamespace(domain=domain.name))
with exp.FrozenReaders() as readers:
    def attempt():
        if release == 'first':
            readers.check(source, domain, registered.old_reader)
        else:
            readers.check_release(source, domain, registered.old_reader, release)
    for _ in range(2):
        try:
            attempt()
        except journal.Refusal as exc:
            code = cli._failure_code(exc)
            assert code == 'EXPORT_READBACK_SOURCE_MISSING', str(exc)
            assert exc.release in ('20261208.1', '20261217.1')
        else:
            raise AssertionError('publication without a checked old source')
    try:
        attempt()
    except journal.Refusal as exc:
        cli._emit(SimpleNamespace(json=True), 'export', 'export_failed', code=exc.code,
                  domain=exc.domain, release=exc.release)
"""


@pytest.mark.parametrize(('release', 'name'), (('first', '20261208.1'), (_RELEASES[1], '20261217.1')))
def test_missing_writing_reader_names_exact_release(installed_like, release, name):
    error = _child(installed_like, _WRITER, release)
    assert (error['code'], error['domain'], error['release']) == ('EXPORT_READBACK_SOURCE_MISSING', 'd_bundle', name)
    assert name in error['message'] and '保留当前版本' in error['message']
    assert '\n' not in error['message']


def test_present_readback_contract_cannot_be_disabled_by_an_empty_output_list():
    from agent_py_agent.agent.user_space import fr_export as exp

    # Both fields are code registrations, never options on a CLI, DB record or writer constructor.
    probe = exp.Probe('agent/user_space/context_bundle_artifacts.py', 'def verify(old, args): return bool(args)')
    publisher = exp.Exporter('empty-page', lambda *_: exp.Page((), None), lambda *_: b'',
                             exp.OldReader(probe, probe, lambda *_: {}))
    assert exp.registry((('d_bundle', publisher),))['d_bundle'].old_reader.required_releases == journal._RELEASES
    assert exp.EXPORTERS[DOMAIN].old_reader.required_releases == ()


def test_detached_receipt_comparison_preserves_preexisting_freeze_without_claiming_execution(sample):
    from agent_py_agent.agent.user_space import fr_export as export

    source, stages = export.inventory(sample.source(), set(), db=sample.db)
    assert stages == ()
    writes = sample.db.total_changes
    mark, plan = source.watermark, source.plan
    leaves = journal.leaf_seal(sample.db, mark, plan)
    current = journal.verification_record(mark, plan, leaves)
    assert current == ('done', {'plan': plan, 'leaves': leaves, 'unchanged_files': DOMAIN})
    # Compare the former wire format, do not persist it or present it to a lowering/authority path.
    prior = 'done', {'plan': plan, 'leaves': leaves, 'releases': list(journal._RELEASES)}
    assert journal.matches_verification(current, mark, plan, leaves)
    assert journal.matches_verification(prior, mark, plan, leaves)
    assert not journal.matches_verification(None, mark, plan, leaves)
    assert sample.db.total_changes == writes


def test_publisher_runs_both_exact_readers_and_wrong_contents_still_refuse(tmp_path):
    from types import SimpleNamespace

    from agent_py_agent.agent.user_space import fr_domain_registry as catalog
    from agent_py_agent.agent.user_space import fr_export as export

    if not (_REPO / '.git').exists():
        pytest.skip('actual historical reader execution needs a checkout with the pinned sources')
    path = tmp_path / 'example.json'
    path.write_text('{"value":1}')
    expected, seen = 1, []
    probe = export.Probe('agent/user_space/context_bundle_artifacts.py', """
def verify(old, args):
    return old._read_bundle_report(Path(args[0])).payload == {'value': args[1]}
""")

    def arguments(_source, release):
        seen.append(release)
        return [str(path), expected]

    writer = export.Exporter('synthetic', lambda *_: export.Page((), None), lambda *_: b'',
                             export.OldReader(probe, probe, arguments))
    domain = catalog.DOMAINS['d_bundle']
    source = SimpleNamespace(watermark=SimpleNamespace(domain=domain.name))
    with export.FrozenReaders() as readers:
        readers.check(source, domain, export.registry(((domain.name, writer),))[domain.name].old_reader)
        assert tuple(seen) == _RELEASES and tuple(readers.trees) == _RELEASES
        expected = 2
        with pytest.raises(journal.Refusal) as err:
            readers.check(source, domain, writer.old_reader)
        assert (err.value.code, err.value.domain) == ('EXPORT_DOMAIN_READBACK', domain.name)
