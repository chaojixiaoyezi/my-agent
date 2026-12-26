"""原产物登记簿的派生定位索引；路径不是授权，读取仍重核原登记及运行归属。"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path

from ..common.json_io import locked_json_path
from ..common.nofollow_fs import (
    _portable_directory,
    _supports_dir_fd,
    list_names_beneath,
    open_directory_beneath,
    read_bytes_beneath,
    unlink_file_beneath,
    write_bytes_atomic_beneath,
)
from ..io.sqlite_scope import (
    connect_projection_sqlite,
    ensure_private_sqlite_beneath,
    scoped_connection,
)
from ..path_access_policy import agent_home_root_for_owner, owner_home_containing

_PARTS = ('data', 'artifacts', '.registry-locations.sqlite3')


@contextmanager
def connection(owner):
    path = Path(owner).joinpath(*_PARTS)
    def factory():
        db = connect_projection_sqlite(path, timeout=5)
        try:
            # 只在空投影安装表时免去回滚日志和 WAL 头同步。已有库绝不降级，
            # 第一条定位也必须在恢复 NORMAL 后才写入。
            empty = db.execute("PRAGMA page_count").fetchone()[0] == 0
            if empty:
                db.execute('PRAGMA synchronous=OFF')
            # 822真实写文件：产物定位库在模式已为2时重复设置，仍多交一笔写事务。
            if db.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
                db.execute('PRAGMA auto_vacuum=INCREMENTAL')
            db.execute('PRAGMA journal_size_limit=1048576')
            db.execute('PRAGMA journal_mode=WAL')
            if empty:
                db.execute('BEGIN')
            else:
                db.execute('PRAGMA synchronous=NORMAL')
            db.execute('CREATE TABLE IF NOT EXISTS refs (artifact_id TEXT NOT NULL, root TEXT NOT NULL, '
                       'run_id TEXT NOT NULL, task_id TEXT NOT NULL, PRIMARY KEY(artifact_id,root))')
            db.execute('CREATE INDEX IF NOT EXISTS refs_task ON refs(task_id,artifact_id,root)')
            db.execute('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY,value TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS discovery_failures (source TEXT NOT NULL, position INTEGER NOT NULL, '
                       'attempts INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(source,position))')
            db.execute('CREATE INDEX IF NOT EXISTS discovery_failure_retry ON discovery_failures(source,attempts,position)')
            if empty:
                db.commit()
                db.execute('PRAGMA synchronous=NORMAL')
            return db
        except BaseException:
            db.close()
            raise
    def source_proof():
        info = Path(owner).stat()
        return info.st_dev, info.st_ino
    with locked_json_path(path):
        ensure_private_sqlite_beneath(owner, _PARTS)
        with scoped_connection(path, False, factory, rebuild_projection=source_proof,
                               shared="artifact_registry_locator") as db:
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise


def _owner_for_root(root):
    agent = agent_home_root_for_owner(root)
    return owner_home_containing(root, agent) if agent is not None else None


def _pending_parts(artifact_id, root):
    key = hashlib.sha256(artifact_id.encode()).hexdigest()
    name = hashlib.sha256(str(root).encode()).hexdigest() + '.json'
    return ('data', 'artifacts', 'locator_pending', key[:2], key, name)


def prepare_record(root, record):
    """原登记前发表精确ID待索引位置；不证明登记完成，不授予内容权限。"""
    root = Path(root).absolute()
    owner = _owner_for_root(root)
    if owner is None or not record.run_id or not record.task_id:
        return
    data = json.dumps({'artifact_id': record.artifact_id, 'root': str(root.relative_to(owner)),
        'run_id': record.run_id, 'task_id': record.task_id}).encode()
    # 保留旧版按编号查找所需的提示，原登记照常同步。
    write_bytes_atomic_beneath(owner, _pending_parts(record.artifact_id, root), data, durable=False)


def publish_record(root, record):
    """只发布定位副本；原registry是唯一登记权威。"""
    root = Path(root).absolute()
    owner = _owner_for_root(root)
    if owner is None or not record.run_id or not record.task_id:
        return
    with connection(owner) as db:
        _put(db, owner, root, record)
    parts = _pending_parts(record.artifact_id, root)
    unlink_file_beneath(owner, parts, durable=False)
    _remove_empty_folder(owner, parts[:-1])


def _remove_empty_folder(owner, parts):
    # 枚举后同一编号仍可能增加待办，只由 rmdir 判断此刻是否为空。
    try:
        if _supports_dir_fd():
            descriptor = open_directory_beneath(owner, parts[:-1])
            try:
                os.rmdir(parts[-1], dir_fd=descriptor)
            finally:
                os.close(descriptor)
        else:
            _portable_directory(owner, parts, create=False).rmdir()
    except FileNotFoundError:  # absent: 已由其他发表者移除，不能再计一次
        return False
    except OSError as exc:
        if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
            return False
        raise
    return True


def _put(db, owner, root, record):
    relative = str(Path(root).relative_to(owner))
    previous = db.execute('SELECT run_id,task_id FROM refs WHERE artifact_id=? AND root=?',
        (record.artifact_id, relative)).fetchone()
    if previous == (record.run_id, record.task_id):
        return
    db.execute('INSERT INTO refs VALUES (?,?,?,?) ON CONFLICT(artifact_id,root) DO UPDATE SET '
               'run_id=excluded.run_id,task_id=excluded.task_id',
               (record.artifact_id, relative, record.run_id, record.task_id))
    db.execute("INSERT INTO meta VALUES ('revision','1') ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1")


def _pending_item(raw):
    if len(raw) > 16384:
        raise ValueError('ARTIFACT_LOCATOR_PENDING_UNREADABLE')
    item = json.loads(raw)
    if not isinstance(item, dict) or any(not isinstance(item.get(key), str) or not item[key]
                                         for key in ('artifact_id', 'root', 'run_id', 'task_id')):
        raise ValueError('ARTIFACT_LOCATOR_PENDING_ID_MISMATCH')
    return item


def settle_pending_for_handoff(owner, check, counts):
    """停服交接才按固定目录层级检查遗留待办。1208 会逐个解码，不能交给它空文件。"""
    parent = ('data', 'artifacts', 'locator_pending')
    for shard in list_names_beneath(owner, parent):
        empty_shard = bool(re.fullmatch('[0-9a-f]{2}', shard))
        for key in list_names_beneath(owner, (*parent, shard)):
            folder = (*parent, shard, key)
            empty = shard == key[:2] and bool(re.fullmatch('[0-9a-f]{64}', key))
            for name in list_names_beneath(owner, folder):
                parts = (*folder, name)
                raw = read_bytes_beneath(owner, parts, max_bytes=16385)
                if raw == b'':
                    check()
                    raw = read_bytes_beneath(owner, parts, max_bytes=16385)
                    if raw == b'':
                        if unlink_file_beneath(owner, parts):
                            counts["empty_pointers"] += 1
                        continue
                if raw is not None:
                    empty = False
                    item = _pending_item(raw)
                    if key != hashlib.sha256(item['artifact_id'].encode()).hexdigest() or shard != key[:2]:
                        raise ValueError('ARTIFACT_LOCATOR_PENDING_ID_MISMATCH')
            if empty:
                check()
                if _remove_empty_folder(owner, folder):
                    counts["empty_folders"] += 1
                    continue
            empty_shard = False
        if empty_shard:
            check()
            if _remove_empty_folder(owner, (*parent, shard)):
                counts["empty_folders"] += 1
