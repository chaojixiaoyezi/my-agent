"""D07：兼容旧封存与月份段，仅回收可证明未发表的暂存族。"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.gateway_parts import owner_retention as archive
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_gateway_receipt_archive import _settled


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield


def _time(year, month, day=1):
    return datetime(year, month, day, tzinfo=timezone.utc).timestamp()


def _seal(paths, key, *, partition_time=None):
    _, expected, _ = _settled(paths, key=key)
    result = archive.seal_gateway_receipts_slice(
        paths, before=100, max_ms=1000, partition_time=partition_time,
    )
    assert result['sealed_requests'] == 1 and not result['errors'], result
    return expected


def _original_response(paths, key):
    return json.loads(archive.lookup_sealed_receipt(paths, f'responses/{key}.json'))


def test_monthly_writer_legacy_flat_read_and_missing_locator_rebuild(tmp_path):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    when = _time(2026, 1)
    expected = {'flat-before': _seal(paths, 'flat-before')}
    expected['january'] = _seal(paths, 'january', partition_time=when)
    expected['february'] = _seal(paths, 'february', partition_time=_time(2026, 2))
    expected['flat-after'] = _seal(paths, 'flat-after')

    folder = paths.root / 'archive'
    manifest = json.loads((folder / 'receipts-manifest.json').read_bytes())
    assert manifest['partition_ranges'] == [[2, '202601'], [3, '202602'], [4, '']]
    names = sorted(file.relative_to(folder).as_posix() for file in folder.glob('**/receipts-seg-*.jsonl'))
    assert names == ['receipts-by-month/202601/receipts-seg-000000000002.jsonl',
                     'receipts-by-month/202602/receipts-seg-000000000003.jsonl',
                     'receipts-seg-000000000001.jsonl', 'receipts-seg-000000000004.jsonl']
    bodies = {name: (folder / name).read_bytes() for name in names}
    for key, value in expected.items():
        assert _original_response(paths, key) == value
        assert archive.gateway_terminal_exists(paths, key + '.json')
        assert not (paths.responses / (key + '.json')).exists()

    index = folder / 'receipts-index.sqlite3'
    index.unlink()
    with pytest.raises(archive.GatewayArchiveCoveragePending):
        _original_response(paths, 'january')
    assert not index.exists()
    for _ in names:
        try:
            archive.seal_gateway_receipts_slice(paths, before=100, rebuild_only=True, staging_time=_time(2026, 2))
        except archive.GatewayArchiveCoveragePending:
            assert not index.exists()
        else:
            break
    assert index.is_file()
    for key, value in expected.items():
        assert _original_response(paths, key) == value
    assert {name: (folder / name).read_bytes() for name in names} == bodies
    assert not list((folder / 'receipt-locator-staging').glob('**/*.sqlite3'))


def test_crash_after_manifest_before_locator_never_becomes_false_absence(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    before = _seal(paths, 'legacy')
    _, expected, _ = _settled(paths, key='crashed')
    publish = archive.write_bytes_atomic_beneath

    def crash_after_manifest(root, parts, content):
        publish(root, parts, content)
        if parts[-1] == 'receipts-manifest.json':
            raise OSError('interrupted after manifest commit')

    with monkeypatch.context() as patch:
        patch.setattr(archive, 'write_bytes_atomic_beneath', crash_after_manifest)
        report = archive.seal_gateway_receipts_slice(paths, before=100, max_ms=1000, partition_time=_time(2026, 3))
        assert report['errors'] and report['sealed_requests'] == 0

    assert _original_response(paths, 'legacy') == before
    assert (paths.responses / 'crashed.json').is_file()
    with pytest.raises(archive.GatewayArchiveCoveragePending):
        _original_response(paths, 'crashed')
    with pytest.raises(archive.GatewayArchiveCoveragePending):
        archive.gateway_terminal_exists(paths, 'never-existed.json')
    archive.seal_gateway_receipts_slice(paths, before=100, rebuild_only=True, staging_time=_time(2026, 3))
    assert _original_response(paths, 'crashed') == expected
    assert not archive.gateway_terminal_exists(paths, 'never-existed.json')


def _draft(paths, when, value):
    month = datetime.fromtimestamp(when, timezone.utc).strftime('%Y%m')
    path = paths.root / 'archive' / 'receipt-locator-staging' / month / 'unpublished.sqlite3'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value)
    os.utime(path, times=(when, when))
    return path


@pytest.mark.parametrize('policy,deleted', [
    (archive.GatewayReceiptStagingRetention(days=40), (False, False, True)),
    (archive.GatewayReceiptStagingRetention(max_entries=1), (False, True, True)),
    (archive.GatewayReceiptStagingRetention(max_bytes=10), (False, True, True)),
])
def test_staging_retention_limits_resume_by_month_and_protect_originals(tmp_path, policy, deleted):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    expected = _seal(paths, 'retain', partition_time=_time(2026, 1))
    months = [_time(2026, 3), _time(2026, 2), _time(2026, 1)]
    drafts = [_draft(paths, when, b'abandoned') for when in months]
    journal = drafts[-1].with_name(drafts[-1].name + '-journal')
    journal.write_bytes(b'rollback')
    os.utime(journal, times=(months[-1], months[-1]))
    unrelated = drafts[-1].with_name('audit-evidence.json')
    unrelated.write_bytes(b'protected')
    asset = paths.root / 'assets' / 'accepted.txt'
    asset.parent.mkdir()
    asset.write_bytes(b'formal asset')

    now = _time(2026, 3, 7)
    off = archive.prune_gateway_receipt_staging_slice(
        paths, archive.GatewayReceiptStagingRetention(), now=now, max_entries=1, max_ms=1000,
    )
    assert off['removed_entries'] == 0 and all(draft.is_file() for draft in drafts)

    with locked_json_path(paths.root / 'archive' / 'receipts-maintenance'):
        with pytest.raises(BlockingIOError):
            archive.prune_gateway_receipt_staging_slice(paths, policy, now=now, max_entries=1, max_ms=1000)
    cursor = None
    for _ in months:
        step = archive.prune_gateway_receipt_staging_slice(
            paths, policy, now=now, max_entries=1, max_ms=1000, cursor=cursor,
        )
        assert step['scanned_entries'] == 1
        cursor = json.loads(json.dumps(step['cursor']))  # 下一拍可由另一个维护进程恢复。
    assert [not draft.exists() for draft in drafts] == list(deleted)
    assert journal.exists() is not deleted[-1]
    assert asset.read_bytes() == b'formal asset' and unrelated.read_bytes() == b'protected'
    assert _original_response(paths, 'retain') == expected


def test_staging_purge_refuses_live_locator_alias_and_missing_coverage(tmp_path):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    when = _time(2026, 3)
    _seal(paths, 'retain', partition_time=when)
    index = paths.root / 'archive' / 'receipts-index.sqlite3'
    saved = index.read_bytes()
    draft = _draft(paths, when, b'placeholder')
    draft.unlink()
    os.link(index, draft)
    options = {'now': when, 'max_entries': 1, 'max_ms': 1000}
    policy = archive.GatewayReceiptStagingRetention(max_bytes=1)
    with pytest.raises(ProjectionReadUnavailableError):
        archive.prune_gateway_receipt_staging_slice(paths, policy, **options)
    assert draft.read_bytes() == saved and index.read_bytes() == saved
    draft.unlink()
    index.unlink()
    replaced = _draft(paths, when, b'still needed for maintenance')
    with pytest.raises(archive.GatewayArchiveCoveragePending):
        archive.prune_gateway_receipt_staging_slice(paths, policy, **options)
    assert replaced.exists()


def test_admin_audit_pages_across_flat_and_monthly_receipts_without_writes(tmp_path):
    from dataclasses import replace

    from agent_py_agent.agent.gateway_parts import runtime_file_retention
    from agent_py_agent.agent.gateway_parts.gateway_history_index import GatewayHistoryIndex
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.recovery import (
        mark_gateway_terminal_projection_complete,
    )
    from agent_py_agent.agent.gateway_parts.request_audit_records import request_outcome_records
    from agent_py_agent.tests.gateway_projections import backfill_audit_step
    from agent_py_agent.tests.test_admin_audit_cursor import query

    paths = gateway_paths_from_root(tmp_path / 'gateway')
    history = GatewayHistoryIndex(paths)
    for index, clock in enumerate((None, _time(2026, 1), _time(2026, 2))):
        key = f'r{index:05}'
        canonical, response, _ = _settled(paths, key=key)
        canonical['owner_id'] = 'local/main'
        for folder in (paths.terminal, paths.done):
            write_json_file_atomic(folder / (key + '.json'), canonical)
        mark_gateway_terminal_projection_complete(paths, key, response)
        history.append(canonical)
        result = archive.seal_gateway_receipts_slice(paths, before=100, max_ms=1000,
                                                     partition_time=clock)
        assert result['sealed_requests'] == 1, result
    backfill_audit_step(history, limit=128)

    def disk_state(*, ignore_wal=False):
        return {
            file.relative_to(paths.root): (file.stat().st_mtime_ns, file.stat().st_size)
            for file in paths.root.rglob('*')
            if not (ignore_wal and file.name.endswith(('-wal', '-shm')))
        }

    def assert_audit_pages():
        first = request_outcome_records(paths, query())
        second = request_outcome_records(paths, query(cursor=first['next_cursor']))
        ids = {row['request_id'] for page in (first, second) for row in page['entries']}
        assert ids == {'r00000', 'r00001', 'r00002'}
        for key in ids:
            direct = request_outcome_records(paths, query(request_id=key))
            assert direct['entries'][0]['source'] == 'terminal'
            denied = request_outcome_records(
                paths, replace(query(request_id=key), allowed_owners=frozenset({'other'})),
            )
            assert denied['entries'] == []

    before = disk_state()
    assert_audit_pages()
    assert disk_state() == before

    with kept_files.writable_process_scope(True):
        kept_files.enable_gateway_on_startup(paths.root)
        runtime_file_retention._ensure_gw_seg_ready(paths)
        assert runtime_file_retention.receipt_places_in_database(paths)
        before_upgraded = disk_state(ignore_wal=True)
        assert_audit_pages()
        assert disk_state(ignore_wal=True) == before_upgraded

def test_partition_rebuild_persists_a_bounded_checkpoint_until_final_publication(tmp_path, monkeypatch):
    from contextlib import closing
    from sqlite3 import connect

    paths = gateway_paths_from_root(tmp_path / 'gateway')
    expected = {str(month): _seal(paths, str(month), partition_time=_time(2026, month))
                for month in (1, 2, 3)}
    directory = paths.root / 'archive'
    index = directory / 'receipts-index.sqlite3'
    index.unlink()
    reads = []
    original_read = archive._append_rebuilt_segment

    def observe_segment(connection, actual_paths, name, **options):
        reads.append(name)
        return original_read(connection, actual_paths, name, **options)

    monkeypatch.setattr(archive, '_append_rebuilt_segment', observe_segment)
    stage = directory / 'receipt-locator-staging' / '202603' / 'unpublished.sqlite3'
    for expected_next in (2, 3):
        with pytest.raises(archive.GatewayArchiveCoveragePending):
            archive.seal_gateway_receipts_slice(paths, before=100, rebuild_only=True, max_entries=1,
                                                max_ms=1000, staging_time=_time(2026, expected_next + 3))
        assert not index.exists() and stage.exists()
        with closing(connect(stage.absolute().as_uri() + '?mode=ro', uri=True)) as connection:
            assert connection.execute('SELECT next_seq FROM rebuild_progress').fetchone() == (expected_next,)
        assert len(reads) == expected_next - 1
        with pytest.raises(archive.GatewayArchiveCoveragePending):
            archive.lookup_sealed_receipt(paths, 'requests/terminal/1.json')

    archive.seal_gateway_receipts_slice(paths, before=100, rebuild_only=True, max_entries=1,
                                       max_ms=1000, staging_time=_time(2026, 6))
    assert index.exists() and not stage.exists()
    assert len(reads) == 3 and len(set(reads)) == 3
    for key, value in expected.items():
        assert _original_response(paths, key) == value


def test_deployment_cli_switch_changes_next_owner_maintenance_and_keeps_mixed_reads(tmp_path, monkeypatch):
    from agent_py_agent.agent.settings import AgentConfig, load_config
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
    from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
    from agent_py_agent.agent.user_space.storage_lanes import LANE_BINDINGS
    from agent_py_agent.cli.parser import main

    if 'gateway_receipt_monthly_partitions' not in AgentConfig.__dataclass_fields__:
        pytest.skip('随独立部署配置字段集成后运行真实 CLI 往返')
    home = ensure_my_agent_home(tmp_path / 'home')
    monkeypatch.setenv('MY_AGENT_HOME', str(home.root))
    deployment = tmp_path / 'deployment.yaml'
    deployment.write_text(f'my_agent_home: {home.root}\ngateway_receipt_monthly_partitions: false\n')
    config = load_config(deployment)
    paths = gateway_paths_from_root(runtime_paths_for_agent(None, home.owner_home_dir, home)['gateway_workspace'])

    def maintenance_cycle(key, now):
        _, response, _ = _settled(paths, key=key)
        # 离上次清理隔了一个月：头一天只记日期、什么都不清，第二天起照常。
        run_owner_retention_if_due(home, now=now - 86400, config=config, include_global_indexes=False,
                                   quota_max_ms=1000, quota_max_entries=4096)
        for offset in range(len(LANE_BINDINGS) + 4):
            result = run_owner_retention_if_due(home, now=now + offset, config=config,
                                                include_global_indexes=False, quota_max_ms=1000, quota_max_entries=4096)
            assert result.ran
            state = json.loads((home.owner_data_dir / 'maintenance.json').read_bytes())
            if not state['maintenance_partial']:
                break
        else:
            pytest.fail('同轮授权维护在有界车道数内未完成')
        assert _original_response(paths, key) == response

    maintenance_cycle('initial-flat', _time(2026, 1, 2))
    assert not config.gateway_receipt_monthly_partitions
    args = ['--config', str(deployment), 'config-set', 'gateway_receipt_monthly_partitions']
    assert main([*args, 'true']) == 0
    maintenance_cycle('enabled-monthly', _time(2026, 2, 2))
    assert config.gateway_receipt_monthly_partitions
    assert (paths.root / 'archive/receipts-by-month/202602/receipts-seg-000000000002.jsonl').is_file()
    assert main([*args, 'false']) == 0
    maintenance_cycle('disabled-flat-again', _time(2026, 3, 2))
    assert not config.gateway_receipt_monthly_partitions
    assert (paths.root / 'archive/receipts-seg-000000000003.jsonl').is_file()
    for key in ('initial-flat', 'enabled-monthly', 'disabled-flat-again'):
        assert _original_response(paths, key)['id'] == key


def test_exact_presence_never_opens_any_flat_or_monthly_body(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    _seal(paths, 'legacy')
    for number in range(8):
        _seal(paths, f'partition-{number}', partition_time=_time(2026, number + 1))
    original = archive.read_bytes_beneath
    calls = []

    def manifest_only(root, relative, **kwargs):
        assert relative == ('archive', 'receipts-manifest.json')
        calls.append(relative)
        return original(root, relative, **kwargs)

    monkeypatch.setattr(archive, 'read_bytes_beneath', manifest_only)
    for key in ('legacy', 'partition-2', 'partition-7'):
        assert archive.gateway_terminal_exists(paths, key + '.json')
    assert calls == []
    assert not archive.gateway_terminal_exists(paths, 'absent.json')
    assert calls == [('archive', 'receipts-manifest.json')]


def test_audit_sqlite_cold_warm_and_missing_sidecar_never_birth_storage(tmp_path):
    from contextlib import closing
    from sqlite3 import connect

    from agent_py_agent.agent.io.readonly_sqlite import (
        ProjectionReadUnavailableError,
        readonly_sqlite_connection,
    )
    from agent_py_agent.agent.io.sqlite_pool import connection_budget_snapshot

    parent = tmp_path / 'nested' / 'private'
    parent.mkdir(parents=True, mode=0o700)
    index = parent / 'history.sqlite3'
    wal = index.with_name(index.name + '-wal')
    shm = index.with_name(index.name + '-shm')
    with closing(connect(index)) as writer:
        writer.execute('PRAGMA journal_mode=WAL').close()
        writer.execute('CREATE TABLE history(body TEXT)').close()
        writer.commit()
        writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').close()
        writer.execute("INSERT INTO history VALUES ('live WAL only')").close()
        writer.commit()
        assert wal.stat().st_size > 0 and shm.is_file()
        source = wal.read_bytes()
        with readonly_sqlite_connection(index, blocking=False, stable_wal_snapshot=True) as reader:
            assert reader.execute('SELECT body FROM history').fetchall() == [('live WAL only',)]
        assert wal.read_bytes() == source

    assert not wal.exists() and not shm.exists()
    watched = {(leaf.stat().st_dev, leaf.stat().st_ino) for leaf in (index, parent, parent.parent, tmp_path)}

    def held_fds():
        identified = set()
        if os.path.isdir('/dev/fd'):
            for name in os.listdir('/dev/fd'):
                try:
                    info = os.fstat(int(name))
                except (ValueError, OSError):
                    continue
                if (info.st_dev, info.st_ino) in watched:
                    identified.add(int(name))
        return identified

    # 真冷快照、WAL 不全、连接本身不存在三种结束路径都退回 SQLite 及父链资源。
    before = held_fds()
    capacity = connection_budget_snapshot()['fds']['pending_open_fds']
    for _ in range(5):
        with readonly_sqlite_connection(index, blocking=False, stable_wal_snapshot=True) as reader:
            assert reader.execute('SELECT count(*) FROM history').fetchone() == (1,)
        assert not wal.exists() and not shm.exists()
        wal.write_bytes(source)
        with pytest.raises(ProjectionReadUnavailableError):
            with readonly_sqlite_connection(index, blocking=False, stable_wal_snapshot=True):
                pytest.fail('缺 SHM 的活 WAL 不可降级为旧 immutable')
        assert not shm.exists() and wal.read_bytes() == source
        wal.unlink()
    assert held_fds() == before
    assert connection_budget_snapshot()['fds']['pending_open_fds'] == capacity
    assert str(index) not in connection_budget_snapshot()['sqlite']['by_db']


def test_disabled_policy_preserves_first_flat_publication_recovery(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / 'gateway')
    _, expected, _ = _settled(paths, key='legacy-first')
    publish = archive.write_bytes_atomic_beneath

    def abort_after_manifest(root, parts, content):
        publish(root, parts, content)
        if parts[-1] == 'receipts-manifest.json':
            raise OSError('legacy publication interrupted')

    folder = paths.root / 'archive'
    with monkeypatch.context() as patch:
        patch.setattr(archive, 'write_bytes_atomic_beneath', abort_after_manifest)
        report = archive.seal_gateway_receipts_slice(paths, before=100, max_ms=1000)
    assert report['sealed_requests'] == 0 and report['errors']
    assert not (folder / 'receipts-index.sqlite3').exists()
    assert not (folder / 'receipts-by-month').exists()
    assert (folder / 'receipts-seg-000000000001.jsonl').is_file()
    assert (paths.terminal / 'legacy-first.json').is_file()
    with pytest.raises(archive.GatewayArchiveCoveragePending):
        _original_response(paths, 'legacy-first')
    archive.seal_gateway_receipts_slice(paths, before=100, max_ms=1000, rebuild_only=True)
    assert _original_response(paths, 'legacy-first') == expected
