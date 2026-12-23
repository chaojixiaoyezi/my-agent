"""Storage-component contracts for SA-5. Synthetic owner directories only; no installer or service.

The catalog fixtures are *reader inputs*, produced by the ordinary K0 and segment APIs without
raising a release generation or manufacturing a service-stop ticket. The selection test stops
before retirement; the retention probe previews actions and never applies them.
"""
from __future__ import annotations

import cProfile
import hashlib
import json
import sqlite3
import time
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage import segment_store
from agent_py_agent.agent.local_storage.segment_store import SegmentStore, initialize_segments
from agent_py_agent.agent.local_storage.stream_frames import SegmentRecord
from agent_py_agent.agent.memory_archive.runtime_fact_source import (
    RuntimeFactSourceRequest,
    write_runtime_fact_source,
)
from agent_py_agent.agent.memory_store import retention_scan
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import context_bundle, kept_files, owner_state
from agent_py_agent.agent.user_space import turn_file_pack as pack
from agent_py_agent.agent.user_space.context_bundle_tool_manifest import (
    build_tool_manifest_summary,
    load_bundle_tool_manifest,
)
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)

CHANNELS = ('local', 'feishu')
DAY = 86400


def _paths(base, channel):
    ident = (OwnerIdentity.local_main() if channel == 'local'
             else OwnerIdentity.provider_user('feishu', 'ou_synthetic_review'))
    owner = resolve_owner_home(base, ident)
    owner.home_dir.mkdir(mode=0o700, parents=True)
    return home_paths_with_owner(home_paths(base), owner)


def _native_k0(root):
    # This import was already supported before turn-file packing. It is NOT an installation of SA-5.
    RuntimeRepository(root / 'runtime.db', instance_id='offline-review')
    path = root / 'review-source.json'
    path.write_bytes(b'{}')
    path.chmod(0o600)

    def decode(key, raw):
        return (owner_state.Row(key, 1, raw),)

    domain = owner_state.Domain(
        'review_input', 1, (owner_state.Source(path.name),), decode,
        lambda k, b: owner_state.canonical_digest(decode(k, b)), lambda rows: ((r.key, r.value) for r in rows),
        lambda rows: (),
    )
    assert owner_state.activate(root, domain, ready=True).state == 'imported'


def _component_record(root, path, body, stamp_ns, *, kind):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    archive = root / 'archive'
    archive.mkdir(mode=0o700, exist_ok=True)
    revision = f'v1-{stamp_ns}-0600-{hashlib.sha256(body).hexdigest()}'
    record = SegmentRecord(path.relative_to(root).as_posix(), revision, stamp_ns / 1e9, body)
    with owner_state._owner(root) as owner:
        scope = owner.key
    with owner_state.segment_catalog(root) as (db, check):
        store = SegmentStore(archive, db, scope=scope, stream=kind)
        store.append(record, source_stamp=revision)
        assert store.read(record.key, revision) == record
        check()
    return record


@pytest.mark.parametrize('channel', CHANNELS)
def test_existing_k0_cannot_authorize_selection_of_a_preupgrade_turn(tmp_path, channel):
    paths = _paths(tmp_path / 'synthetic', channel)
    root = Path(paths.owner_home_dir)
    _native_k0(root)
    # The incumbent software can write turns after its first K0 domain import. No packing-specific
    # activation has occurred. This matches an existing database when the new software first opens it.
    request = RuntimeFactSourceRequest(root=root, request_id='incumbent', status='ok', phase='final')
    with kept_files.writable_process_scope(False):
        fact = Path(write_runtime_fact_source(request)) / 'task.json'
    # Make the ordering deterministic even on filesystems with coarse mtime resolution.
    import os

    with owner_state._owner(root) as owner:
        with owner_state._file_row_snapshot(owner, owner_state._confirmed_file_row_ticket(owner)) as db:
            old_ns = int(db.execute('SELECT MIN(imported_at) FROM meta').fetchone()[0] * 1e9)
    t = max(old_ns + 1_000_000, fact.stat().st_mtime_ns)
    os.utime(fact, ns=(t, t))
    activated = pack._activated_ns(root)
    if activated is None:  # The new feature has not acquired its own activation yet.
        return
    page = pack._Page(t / 1e9 + 2 * pack.TURN_FILE_PACK_GRACE_SECONDS,
                      time.monotonic() + 10, activated)
    _, finished = pack._fact_discover(root, '', page, frozenset())
    assert finished and fact.is_file()
    assert fact.relative_to(root).as_posix() not in [item.relative for item in page.items]


@pytest.mark.parametrize('channel', CHANNELS)
def test_packed_latest_is_the_last_publication_when_wall_clock_steps_back(tmp_path, channel, monkeypatch):
    paths = _paths(tmp_path / 'synthetic', channel)
    root = Path(paths.owner_home_dir)
    _native_k0(root)
    fact = root / 'memory_archive/runtime_facts/synthetic/task.json'
    stamp = time.time_ns()
    for seq, wall in enumerate((stamp / 1e9, stamp / 1e9 - 60)):
        body = json.dumps({'request_id': 'synthetic', 'version_seen': seq}).encode()
        # Only the publishing component clock changes, never the computer clock or the source bytes.
        with monkeypatch.context() as clock:
            clock.setattr(segment_store, 'time', SimpleNamespace(time=lambda: wall))
            _component_record(root, fact, body, stamp + seq, kind=pack.FACT_STREAM)
    latest = pack.read_turn_file(fact)
    assert latest is not None and latest.packed
    assert json.loads(latest.data)['version_seen'] == 1


@pytest.mark.parametrize('channel', CHANNELS)
def test_incremental_writer_preserves_old_facts_after_one_transient_busy(tmp_path, channel, monkeypatch):
    paths = _paths(tmp_path / 'synthetic', channel)
    root = Path(paths.owner_home_dir)
    _native_k0(root)
    fact = root / 'memory_archive/runtime_facts/r-one/task.json'
    old = {'source': 'runtime_fact_source', 'request_id': 'r-one',
           'runtime_progress': {'phase': 'final', 'artifact_refs': ['old-reference']}}
    old_bytes = json.dumps(old).encode()
    _component_record(root, fact, old_bytes, time.time_ns(), kind=pack.FACT_STREAM)
    assert pack.read_turn_file(fact).data == old_bytes
    original, attempts = owner_state._confirmed_file_row_ticket, []

    def busy_once(owner):
        attempts.append(1)
        if len(attempts) == 1:
            raise owner_state._ReadBusy()
        return original(owner)

    # A bounded storage-availability fault, not a different identity or an authorization refusal.
    monkeypatch.setattr(owner_state, '_confirmed_file_row_ticket', busy_once)
    write_runtime_fact_source(RuntimeFactSourceRequest(root=root, request_id='r-one', phase='final',
                              status='ok', incremental=True, artifact_refs=['new-reference']))
    assert attempts
    actual = json.loads(pack.read_turn_file(fact).data)['runtime_progress']['artifact_refs']
    assert actual == ['old-reference', 'new-reference']


@pytest.mark.parametrize('channel', CHANNELS)
def test_hold_added_after_packing_protects_only_referenced_manifest(tmp_path, channel):
    paths = _paths(tmp_path / 'synthetic', channel)
    root = Path(paths.owner_home_dir)
    _native_k0(root)
    summary = build_tool_manifest_summary({'schema_name': 'review', 'visible_tools': ['example']}, paths, save=True)
    manifest = Path(summary['manifest_ref'])
    fact = {'scope': {'task_id': 'hold-later'}, 'tool_manifest': summary}
    body = json.dumps(fact).encode()
    path = root / 'memory_archive/snapshots/context_bundles' / date.today().isoformat() / 'retained.json'
    _component_record(root, path, body, time.time_ns(), kind=pack.BUNDLE_STREAM)
    assert pack.read_turn_file(path).data == body
    assert load_bundle_tool_manifest(fact, snapshot_path=path)
    policy = MemoryRetentionPolicy(legal_hold_task_ids=('hold-later',))

    def preview():
        ctx = retention_scan._RetentionScanContext(paths, None, policy, (), datetime.now(UTC) + timedelta(days=32))
        roots, complete = retention_scan.current_tool_manifest_references(paths)
        actions = retention_scan._context_bundle_actions(ctx)
        assert not ctx.errors
        return complete, summary['manifest_sha256'] in roots, manifest in {v.path for v in actions}

    packed = preview()
    path.write_bytes(body)  # The exact same logical snapshot, now offered as the loose control.
    loose = preview()
    assert loose == (True, True, False)
    assert packed == loose


@pytest.mark.parametrize('channel', CHANNELS)
def test_one_due_page_does_not_stat_all_pre_activation_snapshot_bodies(tmp_path, channel):
    paths = _paths(tmp_path / 'synthetic', channel)
    root = Path(paths.owner_home_dir)
    day = root / 'memory_archive/snapshots/context_bundles' / (date.today() - timedelta(days=40)).isoformat()
    day.mkdir(parents=True)
    for index in range(pack._TURN_FILE_PACK_PAGE_ENTRIES + 16):
        (day / f'turn-{index:04}.json').write_bytes(b'{}')
    now = time.time()
    page = pack._Page(now, time.monotonic() + 10, int(now * 1e9))
    # Count calls of the *real* mtime reader. No mocking of scandir/stat, no timing threshold.
    with cProfile.Profile() as profiler:
        pack._bundle_discover(root, '', page, frozenset())
    queried = sum(row.callcount for row in profiler.getstats() if row.code == context_bundle._safe_mtime.__code__)
    assert queried <= pack._TURN_FILE_PACK_PAGE_ENTRIES, (queried, page.entries)


@pytest.mark.parametrize('stage', ['before_publish', 'after_publish'])
def test_interrupted_segment_publication_reopens_to_one_visible_revision(tmp_path, monkeypatch, stage):
    root = tmp_path / 'segs'
    root.mkdir(mode=0o700)
    catalog = tmp_path / 'catalog.sqlite3'
    original = tmp_path / 'original.json'
    original.write_bytes(b'{"synthetic": true}')
    record = SegmentRecord('review-key', 'review-revision', 1700000000, original.read_bytes())
    original_publish = SegmentStore._publish

    class Interrupted(Exception):
        pass

    def publish(self, *a):
        if stage == 'after_publish':
            original_publish(self, *a)
        raise Interrupted

    with closing(sqlite3.connect(catalog)) as db:
        initialize_segments(db)
        store = SegmentStore(root, db, scope='s', stream=pack.FACT_STREAM)
        with monkeypatch.context() as patch:
            patch.setattr(SegmentStore, '_publish', publish)
            with pytest.raises(Interrupted):
                store.append(record)
    with closing(sqlite3.connect(catalog)) as db:
        reopened = SegmentStore(root, db, scope='s', stream=pack.FACT_STREAM)
        reopened.append(record)
        assert reopened.read(record.key, record.revision).payload == original.read_bytes()
        assert db.execute('SELECT count(*) FROM segment_lookup').fetchone() == (1,)
