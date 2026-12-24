"""SUB-65：真实封存后删除定位器，读口和维护口只能从已提交分段恢复。"""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.gateway_parts import owner_retention as archive
from agent_py_agent.agent.gateway_parts.io import (
    read_json_file_report,
    read_json_snapshot,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery import (
    _terminal_gateway_request_payload,
    mark_gateway_terminal_projection_complete,
)
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import put_kept

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_loose_layout():
    with kept_files.writable_process_scope(False):
        yield


def _rows(index):
    with sqlite3.connect(index.absolute().as_uri() + '?mode=ro', uri=True) as connection:
        return connection.execute('SELECT * FROM receipts ORDER BY path').fetchall()


def _damage(index, damage='missing'):
    for suffix in ('', '-wal', '-shm', '-journal'):
        Path(str(index) + suffix).unlink(missing_ok=True)
    if damage == 'empty':
        index.touch(mode=0o600)
    elif damage == 'no_schema':
        with sqlite3.connect(index) as connection:
            connection.execute('CREATE TABLE unrelated(value TEXT)')


def _tree(root):
    return {path.relative_to(root): (path.stat().st_mode, path.stat().st_mtime_ns,
                                   None if path.is_dir() else path.read_bytes())
            for path in root.rglob('*')
            if not path.name.startswith('gateway_state.sqlite3-')}


def _cold_bytes(paths):
    return {path.name: path.read_bytes() for path in (paths.root / 'archive').iterdir()
            if path.name == 'receipts-manifest.json' or path.name.endswith('.jsonl')}


@pytest.fixture
def sealed(tmp_path):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    originals = {}
    # 两轮真实封存产生两个段，避免只恢复 manifest.last_segment 也能侥幸过测。
    for key in ('first', 'second'):
        response = {'id': key, 'ok': True, 'status': 'done', 'ended_at': 1,
                    'output': '原始答复\u0085\u2028，不能重写'}
        payload = _terminal_gateway_request_payload(
            key, {'id': key, 'user_id': 'alice', 'prompt': 'hello'}, response,
        )
        for folder, body in ((paths.terminal, payload), (paths.done, payload),
                             (paths.responses, response)):
            write_json_file_atomic(folder / f'{key}.json', body)
        mark_gateway_terminal_projection_complete(paths, key, response)
        put_kept(paths.done / f'{key}.chunks.jsonl', b'{"event":"delta","text":"answer"}\n')
        originals.update({str(path.relative_to(paths.root)): path.read_bytes()
                          for folder in (paths.terminal, paths.done, paths.responses,
                                         paths.root / 'projection_state' / 'terminal_complete')
                          for path in folder.iterdir() if path.name.startswith(key) and not path.name.endswith('.lock')})
        result = archive.seal_gateway_receipts_slice(paths, before=100, max_ms=1000)
        assert result['sealed_requests'] == 1 and not result['errors'], result
    index = paths.root / 'archive' / 'receipts-index.sqlite3'
    return paths, index, originals, _rows(index), _cold_bytes(paths)


@pytest.mark.parametrize('damage', ['missing', 'empty', 'no_schema'])
def test_reads_do_not_elect_a_rebuilder_and_maintenance_restores_exact_locator(sealed, damage, monkeypatch):
    paths, index, originals, rows, cold = sealed
    _damage(index, damage)
    before = _tree(paths.root)
    rebuilders = []
    real_rebuild = archive._rebuild_receipt_index

    def recording_rebuild(*args, **kwargs):
        rebuilders.append(threading.current_thread())
        return real_rebuild(*args, **kwargs)

    monkeypatch.setattr(archive, '_rebuild_receipt_index', recording_rebuild)
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, 'start', lambda *_: pytest.fail('读口启动维护线程'))
        for reader in (read_json_file_report, read_json_snapshot):
            first = reader(paths.responses / 'inflight.json')
            assert not first.payload and first.lock_busy and first.load_error is not None
            assert isinstance(first.source_error, archive.GatewayArchiveCoveragePending)
        with pytest.raises(archive.GatewayArchiveCoveragePending):
            archive.lookup_sealed_receipt(paths, 'requests/terminal/first.json')
        with pytest.raises(archive.GatewayArchiveCoveragePending):
            archive.gateway_terminal_exists(paths, 'first.json')
    assert not rebuilders and _tree(paths.root) == before

    report = archive.seal_gateway_receipts_slice(paths, before=100, max_ms=1000)
    assert not report['errors'] and rebuilders == [threading.current_thread()]
    pending = read_json_file_report(paths.responses / 'inflight.json')
    assert pending.payload == {} and pending.load_error is None and not pending.lock_busy
    rebuilt = index.stat()
    assert _rows(index) == rows
    assert rebuilt.st_mode & 0o777 == 0o600
    for relative, expected in originals.items():
        assert archive.lookup_sealed_receipt(paths, relative) == expected
        loose = paths.root / relative
        if relative.endswith('.chunks.jsonl'):
            # 未确认客户端和写入者清退时，封存后的 chunk 原件仍受保护。
            assert loose.read_bytes() == expected
        else:
            assert not loose.exists()
    missing = read_json_file_report(paths.terminal / 'never-existed.json')
    assert missing.payload == {} and missing.load_error is None and not missing.lock_busy
    assert index.stat() == rebuilt
    assert _cold_bytes(paths) == cold


@pytest.mark.parametrize('damage', ['missing', 'empty', 'no_schema'])
def test_maintenance_rebuilds_even_without_new_terminal_candidates(sealed, damage):
    paths, index, _originals, rows, cold = sealed
    _damage(index, damage)

    result = archive.seal_gateway_receipts_slice(paths, before=100, max_ms=1000)

    assert not result['errors'] and result['archived_requests'] == 0, result
    assert index.is_file(), 'an empty maintenance pass must rebuild the locator'
    assert _rows(index) == rows and _cold_bytes(paths) == cold


def test_busy_maintenance_tick_leaves_the_next_tick_resumable(sealed):
    paths, index, _originals, rows, _cold = sealed
    _damage(index)
    with locked_json_path(paths.root / 'archive' / 'receipts-maintenance'):
        report = read_json_file_report(paths.responses / 'inflight.json')
        assert report.lock_busy and report.load_error is not None and report.payload == {}
        with pytest.raises(BlockingIOError):
            archive.seal_gateway_receipts_slice(paths, before=100, max_ms=1000)
        assert not index.exists()
    archive.seal_gateway_receipts_slice(paths, before=100, max_ms=1000)
    settled = read_json_file_report(paths.responses / 'inflight.json')
    assert not settled.lock_busy and settled.load_error is None
    assert _rows(index) == rows


@pytest.mark.parametrize('sequence', [1, 2])
@pytest.mark.parametrize('reader', [True, False])
def test_missing_manifest_segment_fails_closed_without_publishing(sealed, sequence, reader):
    paths, index, _originals, _rows_before, _cold = sealed
    _damage(index)
    (index.parent / f'receipts-seg-{sequence:012d}.jsonl').unlink()
    cold = _cold_bytes(paths)

    if reader:
        with pytest.raises(archive.GatewayArchiveCoveragePending):
            archive.lookup_sealed_receipt(paths, 'requests/terminal/never-existed.json')
    else:
        with pytest.raises(DataCorruptionError):
            archive.seal_gateway_receipts_slice(paths, before=100, max_ms=1000)

    assert not index.exists() and _cold_bytes(paths) == cold
    assert not list(index.parent.glob('.receipts-index.sqlite3.rebuild-*'))


def test_rebuild_does_not_scan_uncommitted_orphan_segment(sealed):
    paths, index, _originals, rows, _cold = sealed
    _damage(index)
    (index.parent / 'receipts-seg-999999999999.jsonl').write_bytes(b'not committed JSON\n')
    archive.seal_gateway_receipts_slice(paths, before=100, max_ms=1000)
    assert archive.lookup_sealed_receipt(paths, 'requests/terminal/first.json') is not None
    assert _rows(index) == rows


def test_rebuild_publishes_only_complete_database_and_cleans_failed_stage(sealed, monkeypatch):
    paths, index, originals, rows, cold = sealed
    _damage(index)
    replace = os.replace
    publications = []

    def fail_publication(source, destination, *args, **kwargs):
        if Path(destination) == index:
            assert not index.exists()
            assert _rows(Path(source)) == rows
            publications.append(source)
            raise OSError('injected locator publication failure')
        return replace(source, destination, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(archive.os, 'replace', fail_publication)
        with pytest.raises(OSError, match='injected locator publication failure'):
            archive.seal_gateway_receipts_slice(paths, before=100, max_ms=1000)
    assert len(publications) == 1 and not index.exists()
    assert not list(index.parent.glob('.receipts-index.sqlite3.rebuild-*'))
    assert _cold_bytes(paths) == cold
    archive.seal_gateway_receipts_slice(paths, before=100, max_ms=1000)
    for relative, expected in originals.items():
        assert archive.lookup_sealed_receipt(paths, relative) == expected


def test_healthy_locator_reads_without_electing_a_rebuilder(sealed):
    paths, index, originals, _rows_before, cold = sealed
    before = index.stat()
    with locked_json_path(paths.root / 'archive' / 'receipts-maintenance'):
        for relative, expected in originals.items():
            assert archive.lookup_sealed_receipt(paths, relative) == expected
    assert index.stat() == before and _cold_bytes(paths) == cold


@pytest.mark.parametrize('index_damage', ['missing', 'empty', 'no_schema', 'corrupt'])
def test_archive_only_http_reads_are_pure_until_owner_maintenance(tmp_path, index_damage):
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
    from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
    from agent_py_agent.agent.user_space.storage_lanes import LANE_BINDINGS
    from agent_py_agent.tests.test_gateway_receipt_archive import _settled
    from agent_py_agent.tests.test_takeover_p1_sealed_progress import _get_json, _running_http

    home = ensure_my_agent_home(tmp_path / 'home')
    paths = gateway_paths_from_root(runtime_paths_for_agent(None, home.owner_home_dir, home)['gateway_workspace'])
    _settled(paths)
    assert archive.seal_gateway_receipts_slice(paths, before=100, max_ms=1000)['sealed_requests'] == 1
    index = paths.root / 'archive' / 'receipts-index.sqlite3'
    cold = _cold_bytes(paths)
    if paths.terminal.exists():
        for path in paths.terminal.iterdir():
            assert path.name.endswith('.lock')
            path.unlink()
        paths.terminal.rmdir()
    _damage(index, index_damage)
    if index_damage == 'corrupt':
        index.write_bytes(b'not a sqlite database')

    from agent_py_agent.agent.user_space import kept_files

    def _settle_gateway_db():
        kept_files.close_connections(paths.root)
        db_path = paths.root / 'gateway_state.sqlite3'
        if db_path.is_file():
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')

    kept_files.enable_gateway_on_startup(paths.root)
    _settle_gateway_db()
    with _running_http(paths) as port:
        before = _tree(paths.root)
        for _ in range(2):
            status, pending = _get_json(port, '/result/request-a', user='admin')
            if index_damage != 'corrupt':
                assert status == 503 and pending['status'] == 'initializing'
                assert pending['error_code'] == 'GATEWAY_ARCHIVE_INDEX_PENDING'
                assert pending['effect_outcome'] == 'not_started' and pending['next_action']
            else:
                assert status == 500 and pending['error_code'] == 'GATEWAY_TERMINAL_RECORD_UNAVAILABLE'
                assert pending['result_load_error']['error_type'] == 'DataCorruptionError'
            for key in ('request-a', 'unknown-request'):
                status, denied = _get_json(port, f'/result/{key}', user='bob')
                # 索引覆盖未就绪时归属无法核对，普通用户同样得可重试 503（H17C-05）；损坏仍按拒绝处理。
                assert status == (403 if index_damage == 'corrupt' else 503) and 'result_load_error' not in denied
        kept_files.close_connections(paths.root)
        assert before == _tree(paths.root)

        for tick in range(len(LANE_BINDINGS)):
            assert run_owner_retention_if_due(home, now=2_000_000 + tick, include_global_indexes=False,
                                              quota_max_ms=1000, quota_max_entries=4096).ran
            try:
                restored = archive.lookup_sealed_receipt(paths, 'requests/terminal/request-a.json')
            except (archive.GatewayArchiveCoveragePending, DataCorruptionError):
                continue
            if restored is not None:
                break
        else:
            pytest.fail('维护未恢复已提交的终态回执定位')
        assert index.is_file() and not paths.terminal.exists()
        assert _cold_bytes(paths) == cold
        _settle_gateway_db()
        after = _tree(paths.root)
        status, terminal = _get_json(port, '/result/request-a', user='alice')
        assert status == 200 and terminal['status'] == 'done' and terminal['ok']
        assert _get_json(port, '/result/request-a', user='admin')[1]['output'] == 'answer'
        assert _get_json(port, '/result/request-a', user='bob')[0] == 403
        assert _get_json(port, '/result/unknown-request', user='admin')[0] == 404
        kept_files.close_connections(paths.root)
        assert _tree(paths.root) == after


def test_owner_maintenance_resumes_after_locator_loss_in_lock_retirement(tmp_path):
    from agent_py_agent.agent.gateway_parts.io import gateway_lock_retirement_scope
    from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
    from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
    from agent_py_agent.agent.user_space.storage_lanes import LANE_BINDINGS
    from agent_py_agent.tests.test_gateway_receipt_archive import _settled
    from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import _old_birth, _write_stop_fact

    home = ensure_my_agent_home(tmp_path / 'home')
    paths = gateway_paths_from_root(runtime_paths_for_agent(None, home.owner_home_dir, home)['gateway_workspace'])
    _settled(paths)
    assert archive.seal_gateway_receipts_slice(paths, before=100, max_ms=1000)['sealed_requests'] == 1
    index = paths.root / 'archive' / 'receipts-index.sqlite3'
    rows, cold = _rows(index), _cold_bytes(paths)
    _write_stop_fact(paths, identity=_old_birth(True)[1])

    def tick(now):
        assert run_owner_retention_if_due(home, now=now, include_global_indexes=False,
                                          quota_max_ms=1000, quota_max_entries=4096).ran
        state = read_json_snapshot(home.owner_data_dir / 'maintenance.json').payload
        return state['storage_maintenance']['cursors'].get('gateway_terminal', {})

    with standalone_lifecycle_guard(paths.root) as held, gateway_lock_retirement_scope(paths, held) as drained:
        assert drained
        for offset in range(len(LANE_BINDINGS)):
            if tick(2_000_000 + offset).get('runtime_directory') == 'archived_turn_locks':
                break
        else:
            pytest.fail('维护未推进到真实归档锁退休车道')
        _damage(index)
        position = tick(2_000_001 + offset)
        assert position.get('runtime_directory') is None and not position['complete']
        assert not index.exists()
        for continued in range(1, len(LANE_BINDINGS) + 1):
            position = tick(2_000_001 + offset + continued)
            assert _cold_bytes(paths) == cold
            if position.get('runtime_directory') == 'archived_turn_locks':
                break
            assert not position['complete']
        else:
            pytest.fail('原维护车道未在有界轮次内恢复封存定位器')
        assert _rows(index) == rows and _cold_bytes(paths) == cold


def test_receipt_locator_commits_each_slow_page_at_default_deadline(tmp_path, monkeypatch):
    from agent_py_agent.tests.test_gateway_receipt_archive import _settled

    paths = gateway_paths_from_root(tmp_path / 'gateway')
    for key in ('first', 'second'):
        _settled(paths, key, output='archived reply\n' * 16_384)
        assert archive.seal_gateway_receipts_slice(paths, before=100, max_ms=1000)['sealed_requests'] == 1
    index = paths.root / 'archive/receipts-index.sqlite3'
    expected_rows, source_bytes = _rows(index), _cold_bytes(paths)
    _damage(index)
    clock = SimpleNamespace(now=0.0)
    clock_view = Mock(wraps=archive.time, monotonic=lambda: clock.now)
    monkeypatch.setattr(archive, 'time', clock_view)
    monkeypatch.setattr(json_io, 'time', clock_view)
    read = archive._append_rebuilt_segment
    verify = archive._verify_rebuilt_manifest_tail
    offsets, verified = {}, []

    def slow_page(connection, paths, segment, *, byte_limit, offset, generation, deadline):
        assert offset == offsets.get(segment, 0)
        page = read(connection, paths, segment, byte_limit=byte_limit, offset=offset,
                    generation=generation, deadline=deadline)
        offsets[segment] = page[1]
        clock.now += 0.030
        return page

    def slow_tail(paths, manifest, segment, generation, length, records):
        verify(paths, manifest, segment, generation, length, records)
        verified.append(segment)
        clock.now += 0.030

    monkeypatch.setattr(archive, '_append_rebuilt_segment', slow_page)
    monkeypatch.setattr(archive, '_verify_rebuilt_manifest_tail', slow_tail)
    byte_limit = 64 * 1024
    for _ in range(64):
        before = sum(offsets.values())
        try:
            archive.seal_gateway_receipts_slice(paths, before=100, max_ms=25,
                                                max_bytes=byte_limit, rebuild_only=True)
        except archive.GatewayArchiveCoveragePending as pending:
            assert not index.exists()
            assert 0 < pending.consumed_bytes == sum(offsets.values()) - before <= byte_limit
            draft, = (index.parent / 'receipt-locator-staging').glob('*/*.sqlite3')
            with closing(sqlite3.connect(draft)) as connection:
                offset, records = connection.execute(
                    'SELECT next_offset, records FROM rebuild_segment_progress WHERE id=1',
                ).fetchone()
                assert offset in {0, list(offsets.values())[-1]}
                assert records <= connection.execute('SELECT COUNT(*) FROM receipts').fetchone()[0]
        else:
            break
    else:
        pytest.fail('完成的冷段页未在 25 ms 维护周期内提交或发布')
    assert offsets == {name: len(raw) for name, raw in source_bytes.items() if name.endswith('.jsonl')}
    assert verified == [next(reversed(offsets))]
    assert _rows(index) == expected_rows and _cold_bytes(paths) == source_bytes
