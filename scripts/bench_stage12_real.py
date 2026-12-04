#!/usr/bin/env python3
"""以本机隔离生产数据副本运行 Gateway、飞书 webhook 与 TUI 控制客户端。"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from contextlib import closing
from hashlib import file_digest, sha256
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

REPO = Path(__file__).resolve().parents[1]
LAB_ROOT = Path('/private/tmp')
CALLBACK_USER = 'ou_stage12_local_replay'
CONFIG_NAME = 'stage12-config.yaml'
DEFAULT_PERIOD_SECONDS = 300
BENCH_PERIODS = (DEFAULT_PERIOD_SECONDS, 600)
DATA = (
    'runtime.db', 'runtime.db-wal', 'conversations', 'data/conversations', 'compact', 'tasks', 'runs',
    'data/local_store', 'data/telemetry', 'data/tool_operation_results', 'data/scheduler',
    'workspace/runtime/services/gateway/responses',
    'workspace/runtime/services/gateway/input_receipts',
)
FEISHU_OWNER = f'providers/feishu/users/{CALLBACK_USER}'
OWNERS = ('local/main', FEISHU_OWNER)
PROTECTED_DATA = ('memory', 'memory_archive', 'memory.md')
COVERAGE_NAME = 'stage12-coverage.json'
DEFERRED_FAMILIES = (
    'tasks', 'runs', 'compact', 'workspace_conversations', 'workspace_local_store_files',
    'second_workspace_local_store', 'data/conversations', 'data/telemetry', 'data/tool_operation_results',
    'workspace/runtime/services/gateway/input_receipts', 'workspace/runtime/services/gateway/responses',
)


def emit(lab: Path, kind: str, fields: dict) -> None:
    with (lab / 'evidence.jsonl').open('a', encoding='utf-8') as stream:
        stream.write(json.dumps({'event': kind, 'time': time.time(), **fields}) + '\n')


def reserve_ports() -> tuple[int, int]:
    with socket.socket() as gateway, socket.socket() as adapter:
        gateway.bind(('127.0.0.1', 0))
        adapter.bind(('127.0.0.1', 0))
        return gateway.getsockname()[1], adapter.getsockname()[1]


def snapshot_jobs(scheduler: Path, lab: Path, owner_id: str) -> None:
    path = scheduler / 'store.json'
    store = json.loads(path.read_text())
    if owner_id.startswith('providers/feishu/users/'):
        owner = {'id': owner_id, 'kind': 'user', 'provider': 'feishu'}
        store['owner'] = owner
        for job in store['jobs'].values():
            job['owner'] = owner
    for job in store['jobs'].values():
        if job.get('status') == 'active':
            job['status'] = 'paused'
    counts = {key: len(store.get(key, {})) for key in ('jobs', 'runs')}
    # 保留历史与旧定义供升级读取，阻止宿主重派发克隆时尚未完成的旧 run。
    store['runs'] = {}
    path.write_text(json.dumps(store, ensure_ascii=False), encoding='utf-8')
    for child in scheduler.iterdir():
        if child.name in {'history.jsonl', 'store.json'} or child.name.startswith('history.'):
            continue
        quarantine = lab / 'disabled-scheduler' / owner_id
        quarantine.mkdir(parents=True, exist_ok=True)
        child.rename(quarantine / child.name)
    emit(lab, 'legacy_scheduler_isolated', dict(owner=owner_id, **counts))


def prepare(lab: Path, sources: dict[str, Path], gateway_port: int, deferred: tuple[str, ...], overlap_policy: str) -> dict:
    home = lab / 'home'
    for name in ('tmp', 'os-home'):
        (lab / name).mkdir()
    snapshots = {}
    independent = len(set(sources.values())) == 2
    for owner_id, source in sources.items():
        owner = home / 'owners' / owner_id
        owner.mkdir(parents=True)
        snapshots[owner_id] = populate_owner(source, owner, lab, owner_id, deferred, include_protected=independent)
    config = {
        'my_agent_home': str(home), 'gateway_port': gateway_port,
        'gateway_per_user_owner_scoping': True,
        'model_backend': 'echo', 'enable_self_learning': False,
        'gateway_auth_token': secrets.token_hex(32),
        'background_owner_workers': 72, 'background_threads_per_owner': 36,
        'gateway_conversation_status_wait_seconds': 10,
        'scheduler_interval_overlap_policy': overlap_policy,
    }
    config_text = ''.join(f'{key}: {json.dumps(value)}\n' for key, value in config.items())
    (lab / CONFIG_NAME).write_text(config_text, encoding='utf-8')
    return snapshots



def _seal_record(path: Path, *, limit: int = 8 * 1024 * 1024) -> dict:
    from scripts.prod_scale_fixture.snapshot import open_dir, regular_stamp

    with open_dir(path.parent) as parent:
        before = regular_stamp(parent, path.name)
        if before is None or not 0 < before[2] <= limit:
            raise ValueError('BENCH_LOCAL_FTS_SEAL_RECORD_MISSING_OR_OVERSIZE')
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path.name, flags, dir_fd=parent), 'rb') as file:
            opened = os.fstat(file.fileno())
            if ((opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != before
                    or opened.st_uid != os.getuid() or opened.st_mode & 0o077):
                raise ValueError('BENCH_LOCAL_FTS_SEAL_RECORD_UNBOUND')
            record = json.loads(file.read(limit + 1))
        if regular_stamp(parent, path.name) != before or not isinstance(record, dict):
            raise ValueError('BENCH_LOCAL_FTS_SEAL_RECORD_UNBOUND')
    return record


def _stable_local_db_bytes(path: Path) -> str:
    from scripts.prod_scale_fixture.snapshot import DB_SUFFIXES, open_dir, regular_stamp

    with open_dir(path.parent) as parent:
        before = {suffix: regular_stamp(parent, path.name + suffix) for suffix in DB_SUFFIXES}
        if before[''] is None or any(stamp and stamp[2] for suffix, stamp in before.items() if suffix):
            raise ValueError('BENCH_LOCAL_FTS_SEALED_DB_UNCHECKPOINTED')
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path.name, flags, dir_fd=parent), 'rb') as file:
            opened = os.fstat(file.fileno())
            if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != before['']:
                raise ValueError('BENCH_LOCAL_FTS_CLONE_BYTES_CHANGED')
            digest = file_digest(file, 'sha256').hexdigest()
            closed = os.fstat(file.fileno())
        after = {suffix: regular_stamp(parent, path.name + suffix) for suffix in DB_SUFFIXES}
        if (after != before
                or (closed.st_dev, closed.st_ino, closed.st_size, closed.st_mtime_ns, closed.st_ctime_ns) != before['']):
            raise ValueError('BENCH_LOCAL_FTS_CLONE_BYTES_CHANGED')
    return digest


def _sealed_local_fts_prefix(source_db: Path, clone_db: Path, identity: object) -> str:
    from scripts.prod_scale_fixture.databases import checkpoint
    from scripts.prod_scale_fixture.snapshot import (
        DB_SUFFIXES,
        clone_database,
        open_dir,
        path_generation,
        regular_stamp,
    )

    for root in source_db.parents:
        if not root.is_relative_to(LAB_ROOT):
            break
        manifest_path = root / 'prod-scale-manifest.json'
        if manifest_path.exists() or manifest_path.is_symlink():
            break
    else:
        raise ValueError('BENCH_LOCAL_FTS_CLONE_SOURCE_IDENTITY_MISMATCH')
    if not root.is_relative_to(LAB_ROOT):
        raise ValueError('BENCH_LOCAL_FTS_CLONE_SOURCE_IDENTITY_MISMATCH')
    manifest = _seal_record(manifest_path)
    if (manifest.get('schema') != 'prod_scale_sealed_capture.v1' or manifest.get('status') != 'published'
            or type(manifest.get('scale')) is not int or manifest['scale'] != 1
            or manifest.get('acceptance') != 'preserved_sealed_source_only' or manifest.get('execution_safe') is not False
            or manifest.get('source_seal_contract') != 'externally_frozen_source_with_generation_checked_shard_roots'):
        raise ValueError('BENCH_LOCAL_FTS_CLONE_SOURCE_IDENTITY_MISMATCH')
    leaf = source_db.relative_to(root)
    body = leaf.parent / 'files'
    shards = manifest.get('shards')
    if not isinstance(shards, list) or not 1 <= len(shards) <= 4096:
        raise ValueError('BENCH_LOCAL_FTS_SEAL_SHARDS_INVALID')
    by_path = {}
    for index, shard in enumerate(shards):
        if not isinstance(shard, dict) or not isinstance(shard.get('path'), str):
            raise ValueError('BENCH_LOCAL_FTS_SEAL_SHARDS_INVALID')
        path = Path(shard['path'])
        if path.is_absolute() or not path.parts or '..' in path.parts or path.as_posix() != shard['path'] or path in by_path:
            raise ValueError('BENCH_LOCAL_FTS_SEAL_SHARDS_INVALID')
        by_path[path] = (index, shard)
    db_entry = by_path.get(leaf)
    body_entries = [entry for path, entry in by_path.items() if path.is_relative_to(body)]
    if db_entry is None or not body_entries:
        raise ValueError('BENCH_LOCAL_FTS_SEAL_LEAF_UNPROVEN')
    index, db_shard = db_entry
    if (db_shard.get('family') != 'local.db' or db_shard.get('files') != 1
            or db_shard.get('logical_bytes') != path_generation(source_db)[3]):
        raise ValueError('BENCH_LOCAL_FTS_SEAL_LEAF_UNPROVEN')
    state = root.parent / ('.sealed-capture-' + root.name)
    with open_dir(state) as fd:
        stat = os.fstat(fd)
        if stat.st_uid != os.getuid() or stat.st_mode & 0o077:
            raise ValueError('BENCH_LOCAL_FTS_SEAL_STATE_UNBOUND')
    binding = _seal_record(state / 'binding.json')
    families = binding.get('families')
    owners = binding.get('owners')
    omitted = binding.get('omitted_family_paths')
    if (not isinstance(families, list) or len(families) != len(shards)
            or owners != manifest.get('owners') or not isinstance(owners, list)
            or not isinstance(omitted, list) or omitted != manifest.get('omitted_family_paths')
            or leaf.as_posix() in omitted or body.as_posix() in omitted
            or not re.fullmatch(r'[0-9a-f]{64}', str(binding.get('plan_digest', '')))):
        raise ValueError('BENCH_LOCAL_FTS_SEAL_STATE_UNBOUND')
    family = families[index]
    if not isinstance(family, dict):
        raise ValueError('BENCH_LOCAL_FTS_SEAL_LEAF_UNPROVEN')
    owner = family.get('owner')
    if (family != {'name': 'local.db', 'path': leaf.as_posix(), 'owner': owner}
            or not isinstance(owner, str) or owner not in owners or not leaf.is_relative_to(Path(owner))
            or _seal_record(state / 'fragments' / str(index) / 'receipt.json') != db_shard):
        raise ValueError('BENCH_LOCAL_FTS_SEAL_LEAF_UNPROVEN')
    for body_index, body_shard in body_entries:
        capture = body_shard.get('capture', {})
        if (families[body_index] != {'name': 'files', 'path': body.as_posix(), 'owner': owner}
                or body_shard.get('family') != 'files' or not isinstance(capture, dict)
                or capture.get('excluded_links_or_special')
                or _seal_record(state / 'fragments' / str(body_index) / 'receipt.json') != body_shard):
            raise ValueError('BENCH_LOCAL_FTS_SEAL_BODY_UNPROVEN')
    origin_value = manifest.get('source')
    if not isinstance(origin_value, str):
        raise ValueError('BENCH_LOCAL_FTS_SEAL_ORIGIN_UNBOUND')
    origin_root = Path(origin_value)
    if (not origin_root.is_relative_to(LAB_ROOT) or '..' in origin_root.parts
            or origin_root.is_relative_to(root) or root.is_relative_to(origin_root)):
        raise ValueError('BENCH_LOCAL_FTS_SEAL_ORIGIN_UNBOUND')
    origin = origin_root / leaf
    generations = binding.get('generations')
    if not isinstance(generations, dict):
        raise ValueError('BENCH_LOCAL_FTS_SEAL_ORIGIN_GENERATION_MISMATCH')

    def check_origin() -> None:
        generation = generations.get(leaf.as_posix())
        if generation is None or path_generation(origin) != generation or identity != generation[:2]:
            raise ValueError('BENCH_LOCAL_FTS_SEAL_ORIGIN_GENERATION_MISMATCH')
        with open_dir(origin.parent) as parent:
            for suffix in DB_SUFFIXES[1:]:
                key = leaf.as_posix() + suffix
                stamp = regular_stamp(parent, origin.name + suffix)
                if key not in generations or (list(stamp) if stamp is not None else None) != generations[key]:
                    raise ValueError('BENCH_LOCAL_FTS_SEAL_ORIGIN_GENERATION_MISMATCH')

    check_origin()
    # 发布回执没有 checkpoint 后摘要。有 WAL 时只用写时复制重放，避免读取原 SQLite 或整库复制。
    if any((stamp := generations[leaf.as_posix() + suffix]) is not None and stamp[2] for suffix in DB_SUFFIXES[1:]):
        with tempfile.TemporaryDirectory(prefix='.fts-seal-check-', dir=clone_db.parent) as scratch:
            replay = Path(scratch) / 'local.db'
            clone_database(origin, replay, portable=False)
            checkpoint(replay)
            origin_digest = _stable_local_db_bytes(replay)
    else:
        origin_digest = _stable_local_db_bytes(origin)
    if _stable_local_db_bytes(source_db) != origin_digest or _stable_local_db_bytes(clone_db) != origin_digest:
        raise ValueError('BENCH_LOCAL_FTS_SEAL_CLONE_BYTES_MISMATCH')
    check_origin()
    return str(origin.parent / 'files') + '/'


def rebind_localstore_clone(source: Path, target: Path) -> dict:
    """核对具体 LocalStore 副本，并沿放大器原合同恢复在途 FTS。"""
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from scripts.prod_scale_fixture.databases import _adopt_fts_job, _tables, quote
    from scripts.prod_scale_fixture.snapshot import open_dir

    original_db, cloned_db = source / 'local.db', target / 'local.db'
    if not cloned_db.is_file():
        return {'status': 'absent'}
    with open_dir(source), open_dir(target):
        if original_db.is_symlink() or cloned_db.is_symlink():
            raise ValueError('BENCH_LOCAL_FTS_CLONE_LINK')
        original = original_db.stat()
        cloned = cloned_db.stat()
    try:
        with open_dir(source / 'files'), open_dir(target / 'files'):
            pass
    except FileNotFoundError:
        return {'status': 'deferred_missing_body_snapshot'}
    if original.st_nlink != 1 or cloned.st_nlink != 1:
        raise ValueError('BENCH_LOCAL_FTS_CLONE_LINK')
    if (original.st_dev, original.st_ino) == (cloned.st_dev, cloned.st_ino):
        raise ValueError('BENCH_LOCAL_FTS_CLONE_NOT_ISOLATED')
    with closing(sqlite3.connect(cloned_db)) as conn:
        tables = _tables(conn)
        if 'maintenance_fts_job' not in tables:
            return {'status': 'absent'}
        jobs = conn.execute(
            'SELECT phase,identity FROM maintenance_fts_job ORDER BY slot LIMIT 2',
        ).fetchall()
        if len(jobs) == 1 and jobs[0][0] == 'complete':
            return {'status': 'complete_unchanged'}
        if len(jobs) != 1:
            raise ValueError('BENCH_LOCAL_FTS_CLONE_SOURCE_IDENTITY_MISMATCH')
        identity = json.loads(jobs[0][1])
        if not isinstance(identity, list) or len(identity) != 2 or any(type(value) is not int for value in identity):
            raise ValueError('BENCH_LOCAL_FTS_CLONE_SOURCE_IDENTITY_MISMATCH')
        sealed_origin = identity != [original.st_dev, original.st_ino]
        source_prefix = (_sealed_local_fts_prefix(original_db, cloned_db, identity) if sealed_origin
                         else str(source / 'files') + '/')
        pairs = (('records', 'content_path'), ('maintenance_fts_docs', 'path'))
        with conn:
            # 保留影子与 delta。文件锚点搬迁属于副本准备，不能重复触发生产写者。
            conn.execute('BEGIN IMMEDIATE')
            triggers = list(conn.execute(
                "SELECT name,sql FROM sqlite_schema WHERE type='trigger' AND tbl_name IN ('records','maintenance_fts_docs')",
            ))
            for name, _ in triggers:
                conn.execute(f'DROP TRIGGER {quote(name)}')
            for table, column in pairs:
                name = quote(column)
                bad = conn.execute(
                    f"SELECT 1 FROM {quote(table)} WHERE {name} LIKE '/%' AND substr({name},1,?)<>? LIMIT 1",
                    (len(source_prefix), source_prefix),
                ).fetchone()
                if bad is not None:
                    raise ValueError('BENCH_LOCAL_FTS_CLONE_UNBOUND_BODY_PATH')
                conn.execute(
                    f"UPDATE {quote(table)} SET {name}='files/' || substr({name},?) WHERE substr({name},1,?)=?",
                    (len(source_prefix) + 1, len(source_prefix), source_prefix),
                )
            for _, sql in triggers:
                conn.execute(sql)
            adoption = _adopt_fts_job(conn, cloned_db, tables)
            if sealed_origin:
                adoption['source_binding'] = 'sealed_original_checkpoint_bytes'
            return adoption


def populate_owner(source: Path, owner: Path, lab: Path, owner_id: str, deferred: tuple[str, ...], *,
                   include_protected: bool = False) -> list[str]:
    from hashlib import sha1

    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from agent_py_agent.agent.common.nofollow_fs import ensure_private_dir
    from scripts.prod_scale_fixture.snapshot import open_dir

    workspace_id = owner.name + '-' + sha1(str(owner).encode()).hexdigest()[:12]
    local_store_dirs = [path for path in source.glob('workspace/runtime/workspaces/*/local_store')
                        if (path / 'local.db').is_file()]
    largest = max(local_store_dirs, default=None, key=lambda path: (path / 'local.db').stat().st_size)
    data = (*DATA, *PROTECTED_DATA) if include_protected else DATA
    paths = [(source / relative, owner / relative) for relative in data if relative not in deferred]
    store_pairs = [] if 'data/local_store' in deferred else [(source / 'data/local_store', owner / 'data/local_store', False)]
    for original in local_store_dirs:
        if original != largest and 'second_workspace_local_store' in deferred:
            continue
        identifier = workspace_id if original == largest else original.parent.name
        target_workspace = owner / 'workspace/runtime/workspaces' / identifier
        target_store = target_workspace / 'local_store'
        store_pairs.append((original, target_store, 'workspace_local_store_files' in deferred))
        if 'workspace_local_store_files' in deferred:
            paths.extend((original / leaf, target_store / leaf) for leaf in
                         ('local.db', 'local.db-wal', 'events.jsonl', 'events-daily'))
        else:
            paths.append((original, target_store))
        if 'workspace_conversations' not in deferred:
            paths.append((original.parent / 'conversations', target_workspace / 'conversations'))
        if 'compact' not in deferred:
            paths.append((original.parent / 'compact', target_workspace / 'compact'))
    copied = []
    for original, target in paths:
        if not original.exists():
            continue
        with open_dir(original.parent):
            if original.is_symlink():
                raise RuntimeError(f'克隆输入含顶层链接 {original.relative_to(source)}')
        ensure_private_dir(target.parent, canonical_root=owner)
        subprocess.run(['/bin/cp', '-cRP', str(original), str(target)], check=True)
        copied.append(str(original.relative_to(source)))
    for original, target, body_deferred in store_pairs:
        adoption = rebind_localstore_clone(original, target)
        emit(lab, 'local_fts_clone_adoption', dict(owner=owner_id, source_store=str(original.relative_to(source)), **adoption))
        if adoption['status'] == 'deferred_missing_body_snapshot' and not body_deferred:
            raise ValueError('BENCH_LOCAL_FTS_CLONE_MISSING_BODY_SNAPSHOT')
    if largest is not None:
        # 只把实验室内真实母本另克隆为脚本可读输入，生产运行库仍按原宿主保护策略隐藏。
        scan_data = owner / 'workspace/stage12-scan-data'
        scan_data.mkdir()
        pairs = ((source / 'runtime.db', 'operations.sqlite'),
                 (largest / 'local.db', 'records.sqlite'),
                 (source / 'runtime.db-wal', 'operations.sqlite-wal'),
                 (largest / 'local.db-wal', 'records.sqlite-wal'))
        for original, name in pairs:
            if original.is_file():
                subprocess.run(['/bin/cp', '-cP', str(original), str(scan_data / name)], check=True)
        history = 'data/scheduler/history.jsonl'
        target = scan_data / history
        target.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(['/bin/cp', '-cP', str(source / history), str(target)], check=True)
    snapshot_jobs(owner / 'data/scheduler', lab, owner_id)
    emit(lab, 'snapshot_ready', dict(owner=owner_id, runtime_bytes=(owner / 'runtime.db').stat().st_size,
         scheduler_history_bytes=(owner / 'data/scheduler/history.jsonl').stat().st_size,
         workspace_local_db_bytes=(largest / 'local.db').stat().st_size if largest else 0,
         deferred_families=deferred, copied_families=copied))
    return copied


def source_coverage(source: Path) -> tuple[dict, set[Path]]:
    """沿现有放大/封存清单绑定源作用域，缺清单时仍可收集诊断证据。"""
    for base in (source, *source.parents):
        if not base.is_relative_to(LAB_ROOT):
            break
        manifest_path = base / 'prod-scale-manifest.json'
        if manifest_path.is_symlink():
            return dict(verified=False, manifest=str(manifest_path), reason='source_manifest_symlink'), set()
        if not manifest_path.is_file():
            continue
        scope = source.relative_to(base)
        try:
            raw = manifest_path.read_bytes()
            manifest = json.loads(raw)
            scale = manifest['scale']
            if manifest['schema'] == 'prod_scale_sealed_capture.v1':
                published = (type(scale) is int and scale == 1 and manifest['status'] == 'published'
                             and str(scope) in manifest['owners'] and manifest['omitted_family_paths'] == [])
                capture_details = {row['path']: row for row in manifest['shards'] if row['logical_bytes'] > 0}
                declared = list(capture_details)
            elif manifest['schema'] == 'prod_scale_fixture.v2':
                published = (type(scale) is int and 2 <= scale <= 10 and manifest['execution_safe'] is True
                             and manifest['overall_source_coverage'] == 'complete'
                             and manifest['dual_owner_source_coverage'] is True
                             and not manifest['overall_source_coverage_blockers']
                             and not manifest['owner_coverage'][str(scope)]['missing_families']
                             and not manifest['owner_coverage'][str(scope)]['integrity_blockers'])
                capture_details = manifest['capture']
                declared = list(capture_details)
            else:
                raise ValueError('未识别的生产来源清单版本')
            declared = {Path(path) for path in declared}
            if any(path.is_absolute() or '..' in path.parts for path in declared):
                raise ValueError('生产来源清单存在越界路径')
            selected = {path.relative_to(scope) for path in declared if path.is_relative_to(scope)}
            for path, details in capture_details.items():
                relative = Path(path)
                if not relative.is_relative_to(scope):
                    continue
                if relative.name in {'files', 'local_store'} and details.get('capture', {}).get('excluded_links_or_special'):
                    published = False
            return dict(verified=published and bool(selected), scale=scale, scope=str(scope),
                        manifest=str(manifest_path), manifest_sha256=sha256(raw).hexdigest()), selected
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            return dict(verified=False, manifest=str(manifest_path), error_type=type(error).__name__), set()
    return dict(verified=False, reason='source_manifest_missing'), set()


def source_owners(source: Path, feishu_source: Path | None = None) -> dict[str, Path]:
    if feishu_source is None:
        return dict.fromkeys(OWNERS, source)
    if (feishu_source.parts[-5:-1] != ('owners', 'providers', 'feishu', 'users')
            or not re.fullmatch(r'[A-Za-z0-9_-]+', feishu_source.name)):
        raise ValueError('BENCH_FEISHU_SOURCE_OWNER_INVALID：请指定隔离快照的规范飞书用户目录')
    return {'local/main': source, f'providers/feishu/users/{feishu_source.name}': feishu_source}


def coverage_plan(source: Path, snapshots: dict[str, list[str]], *, preflight: bool, rounds: int,
                  deferred: tuple[str, ...], feishu_source: Path | None = None,
                  expected_provenance: dict | None = None) -> dict:
    sources = source_owners(source, feishu_source)
    origins, unsealed, store_counts = {}, {}, {}
    missing = {}
    observed_files = {}
    for owner, source_root in sources.items():
        origin, declared = source_coverage(source_root)
        origins[owner] = origin
        required = {Path(path) for path in DATA if path != 'runtime.db-wal'}
        local_stores = list(source_root.glob('workspace/runtime/workspaces/*/local_store/local.db'))
        store_counts[owner] = len(local_stores)
        if (source_root / 'data/local_store/local.db').is_file():
            required.add(Path('data/local_store/files'))
        for database in local_stores:
            store = database.parent.relative_to(source_root)
            required.update((store / 'local.db', store / 'files', store.parent / 'conversations'))
        seal_required = required - {Path('data/local_store'), Path('data/telemetry')}
        unsealed[owner] = sorted(str(path) for path in seal_required
                                  if not any(entry.is_relative_to(path) or path.is_relative_to(entry)
                                             for entry in declared))
        copied = snapshots.get(owner, [])
        cloned = {Path(path) for path in copied}
        missing[owner] = sorted(str(path) for path in required | declared if
                                not any(path.is_relative_to(entry) for entry in cloned)
                                or not (source_root / path).exists())
        files = set(copied) & {'conversations', 'tasks', 'runs'}
        if 'data/scheduler' in copied:
            files.add('scheduler_history')
        observed_files[owner] = sorted(files)
    manifest_keys = {(data.get('manifest'), data.get('manifest_sha256'), data.get('scale')) for data in origins.values()}
    source_issues = []
    if len(set(sources.values())) != 2:
        source_issues.append('independent_owner_sources_missing')
    if len(manifest_keys) != 1:
        source_issues.append('owner_sources_different_manifest_or_scale')
    if any(not data['verified'] or not data.get('manifest_sha256') or data.get('scope') != f'owners/{owner}'
           for owner, data in origins.items()):
        source_issues.append('canonical_source_owner_unverified')
    if expected_provenance is not None and origins != expected_provenance:
        source_issues.append('source_manifest_changed_during_cloning')
    paired = not source_issues
    eligible = (paired and not preflight and rounds in (2, 3) and not deferred
                and all(count >= 2 for count in store_counts.values()) and not any(unsealed.values())
                and set(snapshots) == set(sources) and not any(missing.values()))
    return dict(eligible_for_full_gate=eligible, deferred_families=deferred, source_provenance=origins,
                source_workspace_local_store_count=store_counts, run_owner_ids=list(sources),
                independent_source_owners_verified=paired, source_owner_pair_issues=source_issues,
                source_owner_binding=('independent_source_owners' if feishu_source is not None
                                      else 'one_source_owner_cloned_into_both_runtime_scopes'),
                missing_cloned_families=missing, unsealed_required_families=unsealed,
                observed_workload_file_families=observed_files)


def profile_for(lab: Path, private_home: Path, gateway: int, callback: int) -> str:
    # 全进程树禁止服务外出站，原用户目录禁止读取，写权限由本次隔离实验目录限定。
    lab_path = json.dumps(str(lab))
    blocked = json.dumps(str(private_home))
    rules = [
        '(version 1)', '(allow default)', '(deny network*)',
        f'(deny file-read* (subpath {blocked}))', '(deny file-write*)',
        f'(allow file-write* (subpath {lab_path}) (literal "/dev/null"))',
    ]
    for port in (gateway, callback):
        rules.append(f'(allow network-bind (local ip "localhost:{port}"))')
        rules.append(f'(allow network-inbound (local ip "localhost:{port}"))')
        rules.append(f'(allow network-outbound (remote ip "localhost:{port}"))')
    return '\n'.join(rules)


def freeze_harness(lab: Path) -> Path:
    scripts = Path(__file__).resolve().parent
    entry = scripts / 'bench_stage12_real.py'
    output = lab / 'harness'
    checksums = {}
    for original in (entry, *(scripts / 'stage12_bench').glob('*.py')):
        relative = original.relative_to(scripts)
        target = output / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        contents = original.read_bytes()
        target.write_bytes(contents)
        checksums[str(relative)] = sha256(contents).hexdigest()
    emit(lab, 'harness_source', dict(sha256=checksums))
    return output / entry.name


def freeze_product(lab: Path, revision: str) -> Path:
    commit = subprocess.check_output(['git', 'rev-parse', '--verify', '--end-of-options', revision + '^{commit}'],
                                     cwd=REPO, text=True).strip()
    product = lab / 'product'
    product.mkdir()
    with subprocess.Popen(['git', 'archive', '--format=tar', commit, 'agent_py_agent'], cwd=REPO,
                          stdout=subprocess.PIPE) as archive:
        with tarfile.open(fileobj=archive.stdout, mode='r|') as package:
            package.extractall(product, filter='data')
        if archive.wait():
            raise RuntimeError('无法导出候选提交')
    emit(lab, 'product_source', dict(commit=commit, frozen=True))
    return product


def execute(args) -> None:
    if sys.platform != 'darwin':
        raise RuntimeError('此实验使用 macOS APFS 克隆与 Seatbelt 隔离')
    lab = args.lab.resolve()
    source = args.source.resolve(strict=True)
    feishu_source = args.feishu_source.resolve(strict=True) if args.feishu_source else None
    sources = source_owners(source, feishu_source)
    real_user_home = Path.home().resolve()
    real_home = real_user_home / '.my-agent'
    if not lab.is_relative_to(LAB_ROOT) or any(not root.is_relative_to(LAB_ROOT) for root in sources.values()):
        raise ValueError('隔离数据及结果必须位于 /private/tmp')
    if any(root.is_relative_to(real_home) or root.is_relative_to(lab) or lab.is_relative_to(root)
           for root in sources.values()):
        raise ValueError('输入必须为独立生产快照，且不得与运行根重叠')
    if any((root / 'runtime.db').stat().st_size < 1024 ** 3 for root in sources.values()):
        raise ValueError('runtime.db 未达到该实验的真实生产快照最低体积')
    if args.rounds not in (0, 2, 3):
        raise ValueError('正式放行须选择 2 或 3 轮，0 轮只用于实时协议诊断')
    os.umask(0o077)
    lab.mkdir(mode=0o700)
    gateway_port, callback_port = reserve_ports()
    runner = freeze_harness(lab)
    deferred = tuple(sorted(set(args.defer_family)))
    expected = {owner: source_coverage(root)[0] for owner, root in sources.items()}
    snapshots = prepare(lab, sources, gateway_port, deferred, args.overlap_policy)
    coverage = coverage_plan(source, snapshots, preflight=args.preflight, rounds=args.rounds, deferred=deferred,
                             feishu_source=feishu_source, expected_provenance=expected)
    coverage['period_seconds'] = args.period_seconds
    (lab / COVERAGE_NAME).write_text(json.dumps(coverage), encoding='utf-8')
    emit(lab, 'coverage_plan', dict(**coverage, scheduler_interval_overlap_policy=args.overlap_policy))
    product = freeze_product(lab, args.product_revision)
    profile = lab / 'seatbelt.sb'
    profile.write_text(profile_for(lab, real_user_home, gateway_port, callback_port))
    env = {
        'HOME': str(lab / 'os-home'), 'TMPDIR': str(lab / 'tmp'),
        'MY_AGENT_HOME': str(lab / 'home'), 'MY_AGENT_CONFIG': str(lab / CONFIG_NAME),
        'PYTHONPATH': str(product), 'PYTHONDONTWRITEBYTECODE': '1',
        'PATH': f'{Path(sys.executable).parent}:/opt/homebrew/bin:/usr/bin:/bin',
    }
    subprocess.run(['/usr/bin/sandbox-exec', '-f', str(profile), sys.executable,
                    str(runner), '--lab', str(lab), '--source', str(source),
                    '--rounds', str(args.rounds), '--inside', str(gateway_port), str(callback_port),
                    '--period-seconds', str(args.period_seconds),
                    '--long-owner', args.long_owner, *(['--preflight'] if args.preflight else []),
                    *(arg for family in deferred for arg in ('--defer-family', family))],
                   cwd=product, env=env, check=True)


def request(port: int, route: str, body=None, headers=None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body).encode()
    req = Request(f'http://127.0.0.1:{port}{route}', data=data,
                  headers={'Content-Type': 'application/json', **(headers or {})})
    try:
        with urlopen(req, timeout=15) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        with error:
            return error.code, json.load(error)


def event(key: str, token: str, conversation_id: str, actor: str = CALLBACK_USER) -> dict:
    return {
        'schema': '2.0',
        'header': {'event_type': 'im.message.receive_v1', 'event_id': key, 'token': token},
        'event': {
            'sender': {'sender_id': {'open_id': actor}, 'sender_type': 'user'},
            'message': {'message_id': key, 'chat_id': conversation_id, 'chat_type': 'p2p',
                        'message_type': 'text', 'create_time': str(int(time.time() * 1000)),
                        'content': json.dumps({'text': '/status'})},
        },
    }


def wait_gateway(port: int, headers: dict, proc: subprocess.Popen) -> int:
    stop = time.monotonic() + 120
    while time.monotonic() < stop and proc.poll() is None:
        try:
            status, _ = request(port, '/status', headers=headers)
            if status == 200:
                return status
        except (URLError, OSError):
            pass
        time.sleep(0.25)
    raise RuntimeError(f'隔离 Gateway 未就绪，子进程状态={proc.poll()}，见 gateway.log')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True, help='隔离的 owner 快照目录')
    parser.add_argument('--feishu-source', type=Path, help='同一份隔离封存下的独立飞书个人 owner 快照目录')
    parser.add_argument('--lab', type=Path, required=True, help='全新的隔离运行目录')
    parser.add_argument('--product-revision', default='HEAD', help='固定被测源码提交，默认启动时的 HEAD')
    parser.add_argument('--rounds', type=int, choices=(0, 2, 3), default=3)
    parser.add_argument('--period-seconds', type=int, choices=BENCH_PERIODS, default=DEFAULT_PERIOD_SECONDS,
                        help='隔离基准周期，默认 300 秒，可用 600 秒复核旧基准')
    parser.add_argument('--overlap-policy', choices=('skip', 'coalesce', 'backlog'), default='skip',
                        help='仅应用于本次隔离 Gateway 的定时任务重叠策略')
    parser.add_argument('--long-owner', choices=('chat', 'feishu'), default='chat',
                        help='三个超期任务中，指定拥有两项的通道')
    parser.add_argument('--defer-family', action='append', default=[], choices=DEFERRED_FAMILIES,
                        help='记录尚未封存的数据族并提前做周期诊断，不作为全库放行依据')
    parser.add_argument('--preflight', action='store_true', help='实际大库上的单条调度诊断，不作为放行依据')
    parser.add_argument('--inside', type=int, nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.inside:
        from stage12_bench.driver import run
        run(args, *args.inside)
    else:
        execute(args)


if __name__ == '__main__':
    main()
