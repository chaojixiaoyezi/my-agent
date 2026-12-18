"""File-authoritative K7 component contract. No installed service, stop fence, or admission is simulated."""
from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import pytest

from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
from agent_py_agent.agent.local_storage.store import LocalStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.subagents import coordination
from agent_py_agent.agent.user_space import creation_root_rows as mirror
from agent_py_agent.agent.user_space import fr_domain_registry as catalog
from agent_py_agent.agent.user_space import fr_export as export
from agent_py_agent.agent.user_space import fr_export_state as journal
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import owner_state_rows as rows
from agent_py_agent.agent.user_space.fr_source_identity import _namespace

DOMAIN = 'w_root_lock'
ROOTS = ('prepared-root', 'published-root')


@dataclass
class Sample:
    root: object
    workspace: object
    db: sqlite3.Connection
    ns: rows.Namespace

    def source(self):
        (mark, active), = export.collect(self.db, self.ns.owner, self.ns.epoch)
        assert active
        return export.Source(self.root, mark)


def _guards(ws):
    project = coordination._guard_path(ws)
    paths = [project, project.with_name(project.name + '.lock'), project.with_name('.creation-exclusive-generation.lock')]
    for key in ROOTS:
        stamp = coordination._root_guard_path(ws, key)
        paths.extend((stamp, stamp.with_suffix('.lock')))
    return {p: (p.stat().st_ino, p.stat().st_mtime_ns, p.stat().st_ctime_ns, p.read_bytes())
            if p.exists() else None for p in paths}


def _entity(db, namespace, key, payload):
    # Ordinary fixture row in a detached in-memory store; not a K0 ticket, install, or export receipt.
    ns, _ = rows._ns(db, namespace, create=True)
    raw = mirror._json(payload)
    token = rows._stage(db, ns, key, 0, raw, hashlib.sha256(raw).digest())
    assert rows._publish(db, ns, key, 0, token) == 1


@pytest.fixture(params=('local/main', 'providers/feishu/users/k7-example'))
def sample(tmp_path, request):
    root = tmp_path.resolve() / 'owners' / request.param
    ws = root / 'workspace/runtime/workspaces/example/subagents'
    ws.mkdir(parents=True, mode=0o700)
    ensure_private_sqlite_birth(root / 'runtime.db')
    RuntimeRepository(root / 'runtime.db')
    LocalStore(ws.parent / 'local_store/local.db')
    with coordination.subagent_creation_guard(ws):
        coordination.note_creation_commit(ws)
    for key in ROOTS:
        with coordination.subagent_root_creation_guard(ws, key):
            if key == ROOTS[1]:
                coordination.note_creation_commit(ws)
    with _namespace(root, ws.parent, catalog.DOMAINS[DOMAIN], 'object') as binding:
        loc = binding.workspace
        # In-memory epoch label for the row census only. No authority marker is written to any runtime DB.
        ns = rows.Namespace(binding.physical_owner, '/'.join(loc.location),
                            mirror._json([loc.directory, loc.registration.hex()]).decode(), DOMAIN,
                            f'{binding.physical_owner}:{"0" * 32}:0:0')
    with closing(sqlite3.connect(':memory:')) as db:
        db.execute('BEGIN')
        state._install_file_row_step(db)
        project = coordination._guard_path(ws)
        for i, anchor in enumerate(ROOTS):
            key = mirror._json(['root', anchor]).decode()
            values = mirror._records(mirror._image(project, coordination._root_guard_path(ws, anchor)), key,
                                     {mirror._WORKSPACE_KEY: None, key: None}, None)
            if not i:
                _entity(db, ns, mirror._WORKSPACE_KEY, values[mirror._WORKSPACE_KEY])
            _entity(db, ns, key, values[key])
        db.commit()
        yield Sample(root, ws, db, ns)
    assert not (root / 'owner_state.sqlite3').exists()


def test_capacity_inventory_is_verified_repeatable_and_has_no_outputs(sample):
    before = _guards(sample.workspace)
    writes = sample.db.total_changes
    source = sample.source()
    plans = [export.inventory(source, set(), db=sample.db,
                              disk_for=lambda _directory: pytest.fail('no output capacity for K7'))
             for _ in range(2)]
    assert plans[0] == plans[1] and plans[0][0].plan and not plans[0][1]
    assert sample.db.total_changes == writes and _guards(sample.workspace) == before


@pytest.mark.parametrize('change', ('missing', 'new-generation'))
def test_ordinary_missing_or_stale_published_marker_is_not_rebuilt(sample, change):
    anchor = ROOTS[1]
    if change == 'missing':
        coordination._root_guard_path(sample.workspace, anchor).unlink()  # Own synthetic marker only.
    else:
        with coordination.subagent_root_creation_guard(sample.workspace, anchor):
            coordination.note_creation_commit(sample.workspace)
    before = _guards(sample.workspace)
    writes = sample.db.total_changes
    with pytest.raises(journal.Refusal) as err:
        export.inventory(sample.source(), set(), db=sample.db)
    assert (err.value.code, err.value.domain) == ('EXPORT_DOMAIN_K7_MIRROR_MISMATCH', DOMAIN)
    assert sample.db.total_changes == writes and _guards(sample.workspace) == before


def test_namespace_without_exporter_still_refuses(sample):
    from dataclasses import replace

    _entity(sample.db, replace(sample.ns, domain='a_new_family'), 'new', {'item': 'example'})
    with pytest.raises(journal.Refusal) as err:
        sample.source()
    assert (err.value.code, err.value.domain) == ('EXPORT_DOMAIN_UNREGISTERED', 'a_new_family')


@pytest.mark.parametrize('release', journal._RELEASES)
def test_exact_release_reads_its_own_generated_guard_files_in_bounded_pages(sample, release, monkeypatch):
    if not (Path(__file__).resolve().parents[2] / '.git').exists():
        pytest.skip('this independent historical-reader test needs a checkout with the pinned sources')
    source = sample.source()
    from agent_py_agent.agent.user_space import fr_export_k7 as k7

    # A smaller per-page budget exercises multiple pages with only three fixture rows.
    monkeypatch.setattr(state, '_OWNER_STATE_MAX_ENTRIES', 1)
    before = _guards(sample.workspace)
    seen = []
    with export.FrozenReaders() as readers:
        for page in k7.pages(sample.db, source):
            readers.check_release(page, catalog.DOMAINS[DOMAIN], export.EXPORTERS[DOMAIN].old_reader, release)
            seen.extend(row[0] for row in page.rows)
            assert len(page.rows) == 1
    assert set(seen) == {'', *ROOTS}
    assert _guards(sample.workspace) == before
