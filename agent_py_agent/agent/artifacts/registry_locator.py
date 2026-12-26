"""原产物登记簿的派生定位索引；路径不是授权，读取仍重核原登记及运行归属。"""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path

from ..common.json_io import jsonl_lines, locked_json_path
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
# 读取单个原登记簿时允许解码的最大字节数。
_REGISTRY_DISCOVERY_MAX_BYTES = 2 * 1024 * 1024
# 每页至多检查的运行记录数，剩余项从持久游标继续。
_DISCOVERY_MAX_RECORDS = 4


@contextmanager
def connection(owner):
    path = Path(owner).joinpath(*_PARTS)
    def factory():
        db = connect_projection_sqlite(path, timeout=5)
        try:
            # 只在空投影安装表时免去回滚日志和 WAL 头同步。已有库绝不降级，
            # 第一条定位和游标也必须在恢复 NORMAL 后才写入。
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
    # 仅为定位提示。原登记照常同步，未及写入索引时由运行索引按页补回。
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
    try:
        unlink_file_beneath(owner, parts, durable=False)
        if _supports_dir_fd():
            descriptor = open_directory_beneath(owner, parts[:-2])
            try:
                os.rmdir(parts[-2], dir_fd=descriptor)
            finally:
                os.close(descriptor)
        else:
            _portable_directory(owner, parts[:-1], create=False).rmdir()
    except FileNotFoundError:
        pass
    except OSError:
        pass  # 目录中仍有同ID的其它根待核，不删除其pending。



def repair_record(root, record):
    """调用方已重新核对原登记和归属。待办和定位行可能一起丢失，按原键幂等补回。"""
    publish_record(root, record)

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


def read_object(owner, path):
    raw = read_bytes_beneath(owner, Path(path).relative_to(owner).parts, max_bytes=_REGISTRY_DISCOVERY_MAX_BYTES + 1)
    if raw is None or len(raw) > _REGISTRY_DISCOVERY_MAX_BYTES:
        raise ValueError('ARTIFACT_LOCATOR_SOURCE_UNAVAILABLE')
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError('ARTIFACT_LOCATOR_SOURCE_INVALID')
    return value


def _run_records(owner, root, run_id, task_id):
    from .registry import REGISTRY_RELATIVE_PATH, _record_from_payload
    from .registry_reader import latest_records_from_lines, registry_text

    parts = root.relative_to(owner).parts
    if not parts or '..' in parts:
        raise ValueError('ARTIFACT_LOCATOR_ROOT_INVALID')
    raw = read_bytes_beneath(owner, (*parts, *REGISTRY_RELATIVE_PATH.parts), max_bytes=_REGISTRY_DISCOVERY_MAX_BYTES + 1)
    if not raw:
        return []
    if len(raw) > _REGISTRY_DISCOVERY_MAX_BYTES:
        raise ValueError('ARTIFACT_REGISTRY_READ_BUDGET')
    records, bad = latest_records_from_lines(root / REGISTRY_RELATIVE_PATH,
        jsonl_lines(registry_text(raw)), _record_from_payload)
    if bad:
        raise ValueError('ARTIFACT_REGISTRY_UNREADABLE')
    return [(root, record) for record in records.values()
            if record.run_id == run_id and (task_id is None or record.task_id == task_id)]


def _remember_open(db, owner, unfinished):
    # 游标与越过的未收口根同事务进退。只留相对位置，不能凭此行认定有产物。
    for root, run_id, task_id, source in unfinished:
        value = json.dumps([str(root.relative_to(owner)), run_id, task_id, source])
        key = 'open:' + hashlib.sha256(value.encode()).hexdigest()
        db.execute('INSERT OR IGNORE INTO meta VALUES (?,?)', (key, value))


def _settled(owner, run_id, task_id, source_id):
    if task_id is None:
        from ..subagents.services.persistence.run_index import SubagentRunIndex

        relative = Path(source_id)
        if relative.is_absolute() or '..' in relative.parts or relative.name != 'subagents':
            raise ValueError('ARTIFACT_LOCATOR_CHILD_INDEX_INVALID')
        index = SubagentRunIndex(owner / relative, read_only=True)
        with index.connect() as source:
            index._require_complete(source)
            row = source.execute('SELECT active FROM runs WHERE run_id=?', (run_id,)).fetchone()
        return row is not None and row[0] == 0
    from ..runtime_db.operations import AGENT_RUN_TERMINAL_STATUSES
    from ..user_space import kept_files

    with kept_files.read_leaf(owner, 'user') as source:
        row = source.execute("SELECT status FROM agent_runs WHERE agent_run_id=? AND run_id=? AND role='main'",
                             (source_id, run_id)).fetchone()
    return row is not None and row[0] in AGENT_RUN_TERMINAL_STATUSES


def _open_page(db, after=None):
    if after is None:
        saved = db.execute("SELECT value FROM meta WHERE key='open_after'").fetchone()
        after = saved[0] if saved else 'open:'
    return db.execute("SELECT key,value FROM meta WHERE key GLOB 'open:*' AND key>? ORDER BY key LIMIT ?",
                      (after, _DISCOVERY_MAX_RECORDS + 1)).fetchall()


def _revisit_open(owner, rows, *, stopped=None):
    """先看问答收口已持久化的终态，再读原登记。定位行和复查项同一提交，掉电可重放。"""
    publications, finished = [], []
    for key, value in rows[:_DISCOVERY_MAX_RECORDS]:
        relative, run_id, task_id, source_id = json.loads(value)
        # 交接仍可能中止并重启，停服本身不证明运行已收口。
        done = stopped is None and _settled(owner, run_id, task_id, source_id)
        publications.extend(_run_records(owner, owner / relative, run_id, task_id))
        if done:
            finished.append((key, value))
    if stopped is not None:
        stopped()
    more = len(rows) > _DISCOVERY_MAX_RECORDS
    with connection(owner) as db:
        for root, record in publications:
            _put(db, owner, root, record)
        if finished:
            db.executemany('DELETE FROM meta WHERE key=? AND value=?', finished)
        if stopped is not None:
            return
        if more:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('open_after',?)", (rows[_DISCOVERY_MAX_RECORDS - 1][0],))
        else:
            db.execute("DELETE FROM meta WHERE key='open_after'")


def discover(owner, store, owner_id):
    """每次正式查询只补四个原run定位；持久keyset续页，不枚举运行目录。"""
    from ..subagents.services.persistence.run_index import SubagentRunIndex

    owner = Path(owner).absolute()
    workspace = Path(store.storage.root).parent / 'subagents'
    index = SubagentRunIndex(workspace, read_only=True)
    errors, publications, unfinished = [], [], []
    with connection(owner) as db:
        row = db.execute("SELECT value FROM meta WHERE key='discovery_after'").fetchone()
        saved = row[0] if row else ''
        prior_error = db.execute("SELECT value FROM meta WHERE key='discovery_errors'").fetchone()
        prior_error_count = int(prior_error[0]) if prior_error else 0
        after = int(saved) if saved.isdigit() else 0
    # 文件读取不持有locator写事务；多个reader竞争只会重复同一有界页，不会跳过尚未检查的根。
    with index.connect() as source:
        index._require_complete(source)
        info = index.path.stat()
        generation = f'{info.st_dev}:{info.st_ino}'
        with connection(owner) as db:
            prior = db.execute("SELECT value FROM meta WHERE key='discovery_source'").fetchone()
        high_water = source.execute('SELECT COALESCE(MAX(rowid),0) FROM runs').fetchone()[0]
        if prior is None or prior[0] != generation or after > high_water:
            after, prior_error_count = 0, 0
        rows = source.execute('SELECT rowid,run_id,active FROM runs WHERE rowid>? ORDER BY rowid LIMIT ?',
            (after, _DISCOVERY_MAX_RECORDS + 1)).fetchall()
    for _, run_id, active in rows[:_DISCOVERY_MAX_RECORDS]:
        try:
            state = read_object(owner, workspace / run_id / 'task.json')
            if state.get('canonical_state_ref'):
                state = read_object(owner, Path(state['canonical_state_ref']))
            if state.get('id') != run_id or state.get('owner') != owner_id:
                raise ValueError('ARTIFACT_LOCATOR_OWNER_RUN_MISMATCH')
            root = Path(state.get('agent_run_workspace_dir') or state.get('task_dir') or '')
            publications.extend(_run_records(owner, root, run_id, None))
            if active:
                unfinished.append((root, run_id, None, str(workspace.relative_to(owner))))
        except (OSError, ValueError, TypeError, KeyError) as error:
            errors.append(type(error).__name__)
    with connection(owner) as db:
        for root, record in publications:
            _put(db, owner, root, record)
        current = db.execute("SELECT value FROM meta WHERE key='discovery_after'").fetchone()
        if (current[0] if current else '') == saved:
            _remember_open(db, owner, unfinished)
            next_after = rows[min(_DISCOVERY_MAX_RECORDS, len(rows)) - 1][0] if rows else after
            db.execute("INSERT OR REPLACE INTO meta VALUES ('discovery_after',?)", (str(next_after),))
            db.execute("INSERT OR REPLACE INTO meta VALUES ('discovery_source',?)", (generation,))
            db.execute("INSERT OR REPLACE INTO meta VALUES ('discovery_errors',?)", (str(prior_error_count + len(errors)),))
    return {'coverage': 'partial' if len(rows) > _DISCOVERY_MAX_RECORDS else 'unknown' if prior_error_count + len(errors) else 'complete',
        'after': next_after if 'next_after' in locals() else after, 'source_generation': generation}


def discover_main(owner, store, owner_id, runtime=None):
    """沿宿主主run账每次核四个关联根；缺失或坏关联保留未知，不补造旧登记。"""
    from ..runtime_db.operations import AGENT_RUN_TERMINAL_STATUSES

    if runtime is None:
        return {'coverage': 'unknown', 'after': 0}
    owner = Path(owner).absolute()
    info = runtime.db_path.stat()
    generation = f'main-v1:{info.st_dev}:{info.st_ino}'
    with connection(owner) as db:
        values = dict(db.execute("SELECT key,value FROM meta WHERE key IN ('main_discovery_source','main_discovery_after')"))
        failed = db.execute('SELECT position FROM discovery_failures WHERE source=? ORDER BY attempts,position LIMIT 1',
            (generation,)).fetchone()
    after = int(values.get('main_discovery_after', '0'))
    budget = _DISCOVERY_MAX_RECORDS - int(failed is not None)
    select = ('SELECT ar.rowid AS position,ar.agent_run_id,ar.run_id,ar.status,ar.role,ar.parent_agent_run_id,t.owner_id,'
        't.conversation_task_id,t.thread_id,tr.metadata_json FROM agent_runs ar '
        'LEFT JOIN task_runs tr ON tr.task_run_id=ar.task_run_id '
        'LEFT JOIN tasks t ON t.task_id=tr.task_id ')
    with runtime._runtime_connection() as source:
        high_water = source.execute('SELECT COALESCE(MAX(rowid),0) FROM agent_runs').fetchone()[0]
        if values.get('main_discovery_source') != generation or after > high_water:
            after = 0
        rows = source.execute(select + 'WHERE ar.rowid>? ORDER BY ar.rowid LIMIT ?',
            (after, budget + 1)).fetchall()
        selected = list(rows[:budget])
        if selected:
            after = selected[-1]['position']
        if failed is not None and not any(row['position'] == failed[0] for row in selected):
            retry = source.execute(select + 'WHERE ar.rowid=?', (failed[0],)).fetchone()
            if retry is not None:
                selected.append(retry)
    failures, resolved = set(), {failed[0]} if failed else set()
    publications, unfinished = [], []
    for row in selected:
        resolved.add(row['position'])
        if row['role'] != 'main':
            if not row['role'] and not row['parent_agent_run_id']:
                failures.add(row['position'])  # 旧run缺角色不等于已证非主任务。
            continue
        try:
            if row['owner_id'] != owner_id:
                raise ValueError('ARTIFACT_MAIN_RUNTIME_OWNER_MISMATCH')
            meta = json.loads(row['metadata_json'])
            task_id = meta.get('session_task_ref') or row['conversation_task_id']
            thread_id, run_id = row['thread_id'], row['run_id']
            if store.threads.require(thread_id).owner_id != owner_id:
                raise ValueError('ARTIFACT_MAIN_OWNER_MISMATCH')
            link, error = store.tasks.link_report(thread_id, task_id)
            if error or link is None:
                raise ValueError('ARTIFACT_MAIN_LINK_UNAVAILABLE')
            root = Path(link.task_path)
            publications.extend(_run_records(owner, root, run_id, task_id))
            if row['status'] not in AGENT_RUN_TERMINAL_STATUSES:
                unfinished.append((root, run_id, task_id, row['agent_run_id']))
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            failures.add(row['position'])
    with connection(owner) as db:
        for position in resolved - failures:
            db.execute('DELETE FROM discovery_failures WHERE source=? AND position=?', (generation, position))
        for position in failures:
            db.execute('INSERT INTO discovery_failures(source,position) VALUES (?,?) '
                'ON CONFLICT(source,position) DO UPDATE SET attempts=attempts+1', (generation, position))
        unknown = db.execute('SELECT 1 FROM discovery_failures WHERE source=? LIMIT 1', (generation,)).fetchone() is not None
        for root, record in publications:
            _put(db, owner, root, record)
        current = dict(db.execute("SELECT key,value FROM meta WHERE key IN ('main_discovery_source','main_discovery_after')"))
        if current == values:
            _remember_open(db, owner, unfinished)
            for key, value in {'after': after, 'source': generation}.items():
                db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', ('main_discovery_' + key, str(value)))
    return {'coverage': 'partial' if len(rows) > budget else 'unknown' if unknown else 'complete',
        'after': after, 'examined': len(selected)}


def _pending_item(raw):
    if len(raw) > 16384:
        raise ValueError('ARTIFACT_LOCATOR_PENDING_UNREADABLE')
    item = json.loads(raw)
    if not isinstance(item, dict) or any(not isinstance(item.get(key), str) or not item[key]
                                         for key in ('artifact_id', 'root', 'run_id', 'task_id')):
        raise ValueError('ARTIFACT_LOCATOR_PENDING_ID_MISMATCH')
    return item


def settle_pending_for_handoff(owner, check):
    """停服交接才按固定目录层级检查遗留待办。1208 会逐个解码，不能交给它空文件。"""
    parent = ('data', 'artifacts', 'locator_pending')
    for shard in list_names_beneath(owner, parent):
        for key in list_names_beneath(owner, (*parent, shard)):
            folder = (*parent, shard, key)
            for name in list_names_beneath(owner, folder):
                parts = (*folder, name)
                raw = read_bytes_beneath(owner, parts, max_bytes=16385)
                if raw == b'':
                    check()
                    raw = read_bytes_beneath(owner, parts, max_bytes=16385)
                    if raw == b'':
                        unlink_file_beneath(owner, parts)
                        continue
                if raw is not None:
                    item = _pending_item(raw)
                    if key != hashlib.sha256(item['artifact_id'].encode()).hexdigest() or shard != key[:2]:
                        raise ValueError('ARTIFACT_LOCATOR_PENDING_ID_MISMATCH')


def restore_refs_for_handoff(owner, check):
    """旧版只认 refs。停服时仅逐页检查游标越过的未决根，不从头翻运行史。"""
    try:
        owner.joinpath(*_PARTS).stat(follow_symlinks=False)
    except FileNotFoundError:  # absent: 从未建过定位投影就没有越过运行的发现游标
        return
    after = 'open:'
    while True:
        check()
        with connection(owner) as db:
            rows = _open_page(db, after)
        if not rows:
            return
        _revisit_open(owner, rows, stopped=check)
        if len(rows) <= _DISCOVERY_MAX_RECORDS:
            return
        after = rows[_DISCOVERY_MAX_RECORDS - 1][0]


def lookup(owner, artifact_id):
    owner = Path(owner)
    with connection(owner) as db:
        select = 'SELECT root,run_id,task_id FROM refs WHERE artifact_id=? LIMIT 3'
        rows = db.execute(select, (artifact_id,)).fetchall()
        pending = [] if rows else _open_page(db)
    if pending:
        _revisit_open(owner, pending)
        with connection(owner) as db:
            rows = db.execute(select, (artifact_id,)).fetchall()
    key = hashlib.sha256(artifact_id.encode()).hexdigest()
    parts = ('data', 'artifacts', 'locator_pending', key[:2], key)
    descriptor = None
    try:
        if _supports_dir_fd():
            descriptor = open_directory_beneath(owner, parts)
            pending_root = descriptor
        else:
            pending_root = _portable_directory(owner, parts, create=False)
    except FileNotFoundError:
        pending_root = None
    if pending_root is not None:
        try:
            with os.scandir(pending_root) as entries:
                for index, entry in enumerate(entries):
                    if index >= 3:
                        raise ValueError('ARTIFACT_LOCATOR_PENDING_CONFLICT')
                    raw = read_bytes_beneath(owner, (*parts, entry.name), max_bytes=16385)
                    if not raw:
                        continue
                    item = _pending_item(raw)
                    if item['artifact_id'] != artifact_id:
                        raise ValueError('ARTIFACT_LOCATOR_PENDING_ID_MISMATCH')
                    rows.append((item['root'], item['run_id'], item['task_id']))
        finally:
            if descriptor is not None:
                os.close(descriptor)
    rows = set(rows)
    if len(rows) > 1:
        raise ValueError('ARTIFACT_LOCATOR_ID_CONFLICT')
    if not rows and len(pending) > _DISCOVERY_MAX_RECORDS:
        raise ValueError('ARTIFACT_LOCATOR_DISCOVERY_INCOMPLETE')
    return next(iter(rows)) if rows else None


def page(owner, *, after='', task_id=None, limit=50):
    with connection(owner) as db:
        pending = _open_page(db)
    if pending:
        _revisit_open(Path(owner), pending)
        if len(pending) > _DISCOVERY_MAX_RECORDS:
            raise ValueError('ARTIFACT_LOCATOR_DISCOVERY_INCOMPLETE')
    with connection(owner) as db:
        if task_id is None:
            rows = db.execute('SELECT artifact_id,root,run_id,task_id FROM refs WHERE artifact_id>? '
                'ORDER BY artifact_id,root LIMIT ?', (after, limit + 1)).fetchall()
        else:
            rows = db.execute('SELECT artifact_id,root,run_id,task_id FROM refs WHERE task_id=? AND artifact_id>? '
                'ORDER BY artifact_id,root LIMIT ?', (task_id, after, limit + 1)).fetchall()
    return rows[:limit], rows[limit - 1][0] if len(rows) > limit else None


def revision(owner):
    with connection(owner) as db:
        row = db.execute("SELECT value FROM meta WHERE key='revision'").fetchone()
        info = Path(owner).joinpath(*_PARTS).stat()
    return f'{info.st_dev}:{info.st_ino}:{row[0] if row else "0"}'
