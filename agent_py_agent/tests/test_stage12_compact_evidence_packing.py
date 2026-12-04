"""双 owner 的新写、跨版本冷静期、摘要损坏、反向展开与并发 pin。"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.conversation import store_io as segments
from agent_py_agent.agent.conversation.compact_checkpoint import (
    _read_cold_payload,
    _write_cold_payload,
)
from agent_py_agent.agent.conversation.store_io import ImmutableJsonIndex
from agent_py_agent.agent.conversation.transcript_coverage_proof import (
    PROOF_NAME,
    _verified_proof,
    publish_coverage_proof,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home

_WEEK = 7 * 86400
_START = 1_798_761_600
_IDENTITIES = [OwnerIdentity.local_main(), OwnerIdentity.provider_user('feishu', 'pack-replay')]


@pytest.fixture(params=_IDENTITIES, ids=('tui', 'feishu'))
def root(tmp_path, request):
    return resolve_owner_home(tmp_path, request.param).home_dir / 'compact'


def _ref(raw):
    sha = hashlib.sha256(raw).hexdigest()
    return {'sha256': sha, 'byte_length': len(raw), 'ref': sha + '.json'}


def _raw(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + '\n').encode()


@pytest.fixture(scope='module')
def payloads():
    # 日常回归生成独立内容；上线验收用隔离生产克隆，逐个保留生产写者的格式和摘要。
    selected = os.environ.get('S12_COMPACT_EVIDENCE_CORPUS')
    if not selected:
        return tuple(_raw({'receipt': i, 'messages': [f'消息-{i}']}) for i in range(512))
    result = {}
    for path in Path(selected).glob('*/*.json'):
        if not path.name.startswith('.') and path.name not in result:
            raw = path.read_bytes()
            assert _ref(raw)['ref'] == path.name
            assert _raw(json.loads(raw)) == raw
            result[path.name] = raw
            if len(result) == 512:
                break
    assert len(result) == 512
    return tuple(result.values())


def _run_slices(root, now, grace=_WEEK):
    totals = dict(packed=0, unlinked=0, skipped=0)
    for _ in range(4096):
        report = segments.compact_legacy_compact_evidence_slice(
            root, now=now, unlink_grace_seconds=grace, max_ms=75, max_entries=128)
        assert report['visited'] <= 128, report
        for key in totals:
            totals[key] += report[key]
        if report['complete']:
            return totals
    pytest.fail(f'迁移游标没有完成一轮：{totals}')


def _coverage(root, tid, checkpoint):
    class Coverage:
        reference = None
        index = segments.CompactEvidenceIndex(root, ('evidence', tid, 'indexes'))

        def __and__(self, ids):
            return set()

        def covers_checkpoint(self, candidate):
            return candidate == checkpoint

    positions = SimpleNamespace(entries=[], identity=(3, 5), through=0)
    publish_coverage_proof(root, SimpleNamespace(thread_id=tid, compact_checkpoint_id=checkpoint),
                           positions, 0, 0, (3, 5), Coverage())
    proof = _verified_proof(root, tid, positions)
    assert proof and proof[0]['checkpoint_id'] == checkpoint


@pytest.mark.parametrize('scale', [1, 2])
def test_native_packing_and_indexless_idempotent_rollback(root, payloads, scale):
    originals = {}
    for replica in range(scale):
        tid = f'native-{replica}'
        for raw in payloads:
            ref = _write_cold_payload(root, tid, json.loads(raw))
            assert ref == _ref(raw)
            originals[('evidence', tid, ref['ref'])] = raw
        for namespace in ('indexes', 'timeline'):
            index = segments.CompactEvidenceIndex(root, ('evidence', tid, namespace), ordered=namespace == 'timeline')
            key = hashlib.sha256(namespace.encode()).hexdigest()
            ref = index.put(None, key, {'generation': 1})
            assert index.get(ref, key) == {'generation': 1}
            parts = (*index.parts, ref['ref']['ref'])
            originals[parts] = segments.read_packed(root, parts, max_bytes=1024)
        _coverage(root, tid, 'head-one')
        _coverage(root, tid, 'head-two')
        parts = ('evidence', tid, PROOF_NAME)
        originals[parts] = segments.read_packed(root, parts, max_bytes=4096)
    files = [p for p in root.rglob('*') if p.is_file()]
    assert len(files) <= 5 and all(p.parent == root / 'segments' for p in files)
    assert len(originals) / len(files) > 100
    for parts, raw in originals.items():
        assert segments.read_evidence(root, parts, max_bytes=len(raw)) == raw
    # 模拟索引完全丢失，主要段仍能独立校验和展开。
    (root / 'segments' / 'index.sqlite3').rename(root.parent / 'offline-index')
    assert not segments.unpack_segments_to_legacy(root, since_ts=4_100_000_000)['restored']
    assert segments.unpack_segments_to_legacy(root) == dict(restored=len(originals), unchanged=0, conflicts=0, skipped=0)
    assert all(root.joinpath(*parts).read_bytes() == raw for parts, raw in originals.items())
    assert segments.unpack_segments_to_legacy(root) == dict(restored=0, unchanged=len(originals), conflicts=0, skipped=0)
    for replica in range(scale):
        tid = f'native-{replica}'
        ref = _ref(payloads[-1])
        assert _read_cold_payload(root, tid, ref) == json.loads(payloads[-1])
        for namespace in ('indexes', 'timeline'):
            parts, raw = next((p, v) for p, v in originals.items() if p[1:3] == (tid, namespace))
            assert ImmutableJsonIndex(root, parts[:-1])._load({'ref': _ref(raw), 'maximum': None}) == json.loads(raw)


@pytest.mark.parametrize('scale,grace_after', [(1, _WEEK), (2, 0)])
def test_legacy_two_phase_keeps_exact_rollback_bytes_and_leaves_only_damaged_locked(root, payloads, scale, grace_after):
    paths = {}
    for replica in range(scale):
        directory = root / 'evidence' / f'legacy-{replica}'
        directory.mkdir(parents=True)
        for raw in payloads:
            target = directory / _ref(raw)['ref']
            target.write_bytes(raw)
            paths[target] = raw
    broken = directory / 'broken.json'
    broken.write_bytes(b'{"truncated":')
    active = directory / 'active.json'
    active.write_bytes(b'{"active":true}')
    with locked_json_path(active):
        first = _run_slices(root, _START)
        assert first['packed'] == len(paths) and first['skipped'] >= 2 and not first['unlinked']
        assert all(path.read_bytes() == raw for path, raw in paths.items())
        assert all(segments.read_packed(root, path.relative_to(root).parts, max_bytes=len(raw)) == raw
                   for path, raw in paths.items())
        assert _run_slices(root, _START + _WEEK - 1)['unlinked'] == 0
        assert all(path.read_bytes() == raw for path, raw in paths.items())
        cut = _START + _WEEK if grace_after else _START + 1
        report = _run_slices(root, cut, grace_after)
        assert report['unlinked'] == len(paths)
        assert not any(path.exists() for path in paths)
        assert broken.read_bytes() == b'{"truncated":' and active.read_bytes() == b'{"active":true}'
        for path, raw in paths.items():
            assert _read_cold_payload(root, path.parent.name, _ref(raw)) == json.loads(raw)
        assert segments.unpack_segments_to_legacy(root)['restored'] == len(paths)
        assert all(path.read_bytes() == raw for path, raw in paths.items())


def test_damaged_volume_source_replacement_and_held_source(root):
    tid = 'integrity'
    parts = ('evidence', tid, 'mutable.json')
    leaf = root.joinpath(*parts)
    leaf.parent.mkdir(parents=True)
    old, changed = b'{"v":1}', b'{"v":2}'
    leaf.write_bytes(old)
    assert _run_slices(root, _START)['packed'] == 1
    volume, = (root / 'segments').glob('*.cepack')
    with closing(sqlite3.connect(volume)) as db, db:
        db.execute('UPDATE records SET raw=?', (changed,))
    assert _run_slices(root, _START + _WEEK)['unlinked'] == 0
    assert segments.read_evidence(root, parts, max_bytes=100) == old
    assert segments.unpack_segments_to_legacy(root)['skipped'] == 1
    with closing(sqlite3.connect(volume)) as db, db:
        db.execute('UPDATE records SET raw=?', (old,))
    # 即使旧原件的名字相同，更换 inode/正文后也要重新冷却。
    leaf.unlink()
    leaf.write_bytes(changed)
    assert _run_slices(root, _START + _WEEK + 31)['unlinked'] == 0
    assert leaf.read_bytes() == changed


def test_concurrent_pins_gc_and_sharded_legacy_node(root):
    scope = ('evidence', 'graph', 'indexes')
    index = segments.CompactEvidenceIndex(root, scope)
    with ThreadPoolExecutor(max_workers=8) as pool:
        refs = list(pool.map(lambda i: index.put(None, str(i), i), range(24)))
    graph = segments.evidence_node_store(root, scope)
    graph.pin('winner', 2, refs[:1], committed=True)
    graph.pin('loser', 2, refs[1:2])
    graph.collect(generation=2, cutoff=4_100_000_000, limit=128)
    assert index.get(refs[0], '0') == 0
    assert not any(segments.read_packed(root, (*scope, ref['ref']['ref']), max_bytes=1024) for ref in refs[1:])
    raw = b'{"entries":{"old":42}}\n'
    ref = _ref(raw)
    source = root.joinpath(*scope, ref['sha256'][:2], ref['ref'])
    source.parent.mkdir(parents=True)
    source.write_bytes(raw)
    assert index.get({'ref': ref, 'maximum': None}, 'old') == 42
    _run_slices(root, _START, 0)
    assert not source.exists() and index.get({'ref': ref, 'maximum': None}, 'old') == 42
    assert segments.unpack_segments_to_legacy(root)['restored'] == 2


def test_utc_rotation_unchanged_since_boundary_and_pragmas(root):
    monday = 1_792_972_800
    payload = {'value': 'x' * 6000}
    for n, stamp in enumerate((monday, monday, monday + _WEEK)):
        raw = _raw({**payload, 'n': n})
        segments.write_evidence(root, ('evidence', 'period', _ref(raw)['ref']), raw,
                                period='week', max_bytes=24576, now=stamp)
    volumes = list((root / 'segments').glob('*.cepack'))
    assert len(volumes) == 3 and all(p.name.startswith('week-') for p in volumes)
    assert all(p.stat().st_size <= 24576 for p in volumes)
    for path in (*volumes, root / 'segments' / 'index.sqlite3'):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute('PRAGMA auto_vacuum').fetchone() == (2,)
    assert segments.unpack_segments_to_legacy(root, since_ts=monday + _WEEK)['restored'] == 1


def test_phase_two_rechecks_lock_and_resumes_after_quarantine_rename(root):
    raw = _raw({'received': True})
    leaf = root / 'evidence' / 'resume' / _ref(raw)['ref']
    leaf.parent.mkdir(parents=True)
    leaf.write_bytes(raw)
    assert _run_slices(root, _START)['packed'] == 1
    with locked_json_path(leaf):
        assert not _run_slices(root, _START + _WEEK)['unlinked']
        assert leaf.read_bytes() == raw
    stage = leaf.with_name('.pack-unlink-' + hashlib.sha256(leaf.name.encode()).hexdigest())
    leaf.rename(stage)
    assert _run_slices(root, _START + _WEEK + 31)['unlinked'] == 1
    assert not stage.exists() and not leaf.exists()
    assert _read_cold_payload(root, 'resume', _ref(raw)) == {'received': True}


def test_indexless_restore_only_replaces_the_observed_previous_proof(root):
    tid = 'proof'
    _coverage(root, tid, 'first')
    assert segments.unpack_segments_to_legacy(root)['restored'] == 1
    path = root / 'evidence' / tid / PROOF_NAME
    previous = path.read_bytes()
    _run_slices(root, _START)
    _coverage(root, tid, 'second')
    newest = segments.read_packed(root, ('evidence', tid, PROOF_NAME), max_bytes=4096)
    assert path.read_bytes() == previous
    (root / 'segments' / 'index.sqlite3').rename(root.parent / 'offline-index')
    path.write_bytes(b'{"manual":true}')
    assert segments.unpack_segments_to_legacy(root)['conflicts'] == 1
    assert path.read_bytes() == b'{"manual":true}'
    path.write_bytes(previous)
    assert segments.unpack_segments_to_legacy(root)['restored'] == 1
    assert path.read_bytes() == newest


@pytest.mark.parametrize('cap,length', [(1024, 9047), (50 * 1024 * 1024, 50 * 1024 * 1024 + 37)])
def test_record_spans_hard_physical_limit_and_unfolds_without_lookup_index(root, cap, length):
    raw = b'{"value":"' + b'a' * length + b'"}'
    parts = ('evidence', 'oversize', _ref(raw)['ref'])
    segments.write_evidence(root, parts, raw, period='week', max_bytes=cap, now=_START)
    pieces = list((root / 'segments').glob('week-*.parts/*.part'))
    assert len(pieces) >= 2 and max(p.stat().st_size for p in pieces) <= cap
    assert segments.read_packed(root, parts, max_bytes=len(raw)) == raw
    (root / 'segments' / 'index.sqlite3').rename(root.parent / 'offline-index')
    assert segments.unpack_segments_to_legacy(root, since_ts=_START)['restored'] == 1
    assert root.joinpath(*parts).read_bytes() == raw
    pieces[0].unlink()
    assert segments.unpack_segments_to_legacy(root)['skipped'] == 1
    assert root.joinpath(*parts).read_bytes() == raw


def test_existing_native_graph_keeps_committed_and_reclaims_failed_packed_nodes(root):
    scope = ('evidence', 'upgrade', 'indexes')
    original = ImmutableJsonIndex(root, scope, durable_nodes=True)
    prior = original.put(None, 'before', True)
    native = segments.evidence_node_store(root, scope)
    native.pin('old-head', 1, [prior], committed=True)
    current = segments.CompactEvidenceIndex(root, scope)
    with current.write_batch():
        live = current.put(prior, 'after', True)
        lost = current.put(prior, 'abandoned', True)
        assert current.get(live, 'before') is True
    native.pin('new-head', 2, [live], committed=True)
    native.pin('failed-head', 2, [lost])
    native.collect(generation=2, cutoff=4_100_000_000, limit=128)
    assert original.get(prior, 'before') is True
    assert current.get(live, 'after') is True
    assert segments.read_packed(root, (*scope, lost['ref']['ref']), max_bytes=4096) is None


def test_packed_thread_paging_and_retirement_are_owner_local(root):
    for tid in ('a', 'aa', 'b'):
        _write_cold_payload(root, tid, {'owner': tid})
    cursor = {}
    seen = []
    while True:
        tid, cursor, _, complete = segments.next_packed_thread(root, cursor)
        if complete:
            break
        seen.append(tid)
    assert seen == ['a', 'aa', 'b']
    while (candidate := segments.retired_segment_path(root, 'a')) is not None:
        assert segments.purge_retired_segment_path(root, 'a', candidate)
    assert segments.unpack_segments_to_legacy(root)['restored'] == 2
    assert not (root / 'evidence' / 'a').exists()


def test_migration_rejects_changed_digest_and_symlink_without_following_it(root, tmp_path):
    body = _raw({'sealed': True})
    leaf = root / 'evidence' / 'boundary' / _ref(body)['ref']
    leaf.parent.mkdir(parents=True)
    leaf.write_bytes(_raw({'sealed': False}))
    external = tmp_path / 'separate.json'
    external.write_bytes(body)
    link = leaf.with_name('linked.json')
    link.symlink_to(external)
    result = _run_slices(root, _START, 0)
    assert result['skipped'] >= 2 and result['packed'] == result['unlinked'] == 0
    assert link.is_symlink() and external.read_bytes() == body and leaf.exists()


def test_transcript_and_tool_loop_coverage_accept_original_hamt_handle(root):
    from agent_py_agent.agent.conversation.compact_summary_view import (
        _IndexedMessageCoverage,
        _IndexedToolCoverage,
    )

    tid = 'carried'
    scope = ('evidence', tid, 'indexes')
    segments.remember_checkpoint_policy(root, tid, 'week', 65536)
    tree = segments.CompactEvidenceIndex(root, scope)
    old_reader = ImmutableJsonIndex(root, scope)
    with tree.write_batch():
        msg = tree.put(None, 'outside-recent-window', True)
        key = ('run', 'attempt', 'turn', 'call')
        tool_ref = dict(zip(('run_id', 'attempt_id', 'turn_id', 'call_id'), key, strict=True))
        tool = tree.put(None, json.dumps(tool_ref, sort_keys=True), {'ref': tool_ref, 'order': 0})
    messages = _IndexedMessageCoverage((), old_reader, msg, 1, 'old')
    tools = _IndexedToolCoverage((), old_reader, tool, 1)
    assert 'outside-recent-window' in messages and tools.contains_key(key)
    assert (messages.index.period, messages.index.max_bytes) == ('week', 65536)
    thread = SimpleNamespace(thread_id=tid, compact_checkpoint_id='current')
    positions = SimpleNamespace(entries=[], identity=(1, 2), through=0)
    publish_coverage_proof(root, thread, positions, 0, 0, (1, 2), messages)
    with closing(sqlite3.connect(root / 'segments' / 'index.sqlite3')) as db:
        volume = db.execute('SELECT volume FROM items WHERE path=?', ('/'.join(('evidence', tid, PROOF_NAME)),)).fetchone()
    assert volume and volume[0].startswith('week-')


def test_crashed_unlink_restores_legacy_name_if_segment_fails_verification(root):
    body = _raw({'survives': 'interruption'})
    leaf = root / 'evidence' / 'interrupted' / _ref(body)['ref']
    leaf.parent.mkdir(parents=True)
    leaf.write_bytes(body)
    assert _run_slices(root, _START)['packed'] == 1
    stage = leaf.with_name('.pack-unlink-' + hashlib.sha256(leaf.name.encode()).hexdigest())
    leaf.rename(stage)
    volume, = (root / 'segments').glob('*.cepack')
    with closing(sqlite3.connect(volume)) as db, db:
        db.execute("UPDATE records SET raw=x'00'")
    receipt = _run_slices(root, _START + _WEEK)
    assert not receipt['unlinked'] and receipt['skipped']
    assert leaf.read_bytes() == body and not stage.exists()


@pytest.mark.parametrize('cursor_kind', ['queued', 'directory_page'])
def test_zero_grace_consumes_stale_scan_only_with_readable_packed_head(root, cursor_kind):
    body = _raw({'preserved': 'zero-grace'})
    name = _ref(body)['ref']
    leaf = root / 'evidence' / 'scan-resume' / name
    parts = leaf.relative_to(root).parts
    leaf.parent.mkdir(parents=True)
    leaf.write_bytes(body)
    assert _run_slices(root, _START)['packed'] == 1
    index = root / 'segments' / 'index.sqlite3'

    def resume_at_leaf():
        state = {'frames': [], 'queued': []}
        if cursor_kind == 'queued':
            state['queued'].append(parts)
        else:
            state['frames'].append([list(parts[:-1]), {}, [name], True])
        with closing(sqlite3.connect(index)) as database, database:
            database.execute("INSERT OR REPLACE INTO cursors VALUES('scan',?)", (json.dumps(state),))

    resume_at_leaf()
    receipt = segments.compact_legacy_compact_evidence_slice(root, now=_START, unlink_grace_seconds=0, max_ms=2000)
    assert receipt['complete'] and receipt['unlinked'] == 1 and not receipt['errors'], receipt
    assert not leaf.exists()
    assert segments.read_packed(root, parts, max_bytes=len(body)) == body

    # 同样的旧游标不能掩盖封段损坏。
    volume, = (root / 'segments').glob('*.cepack')
    with closing(sqlite3.connect(volume)) as database, database:
        database.execute('UPDATE records SET raw=zeroblob(size)')
    resume_at_leaf()
    damaged = segments.compact_legacy_compact_evidence_slice(root, now=_START, unlink_grace_seconds=0, max_ms=2000)
    assert damaged['errors'] == {'OSError': 1} and not damaged['unlinked'], damaged
