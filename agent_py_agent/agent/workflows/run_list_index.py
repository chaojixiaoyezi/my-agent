"""运行列表投影只提供候选，规范运行快照决定事实。"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from itertools import islice
from pathlib import Path

from ..assets import _verify_directory_beneath
from ..common.json_io import locked_json_path
from ..common.nofollow_fs import (
    _supports_dir_fd,
    ensure_private_dir,
    list_names_beneath,
    open_directory_beneath,
    write_text_atomic_beneath,
)
from ..io.sqlite_probe import (
    lowest_free_descriptor,
    require_plain_sqlite_files,
    sqlite_readonly_probe_uri,
)
from ..plugin_host.errors import HostAPIError
from .models import safe_path, safe_path_part


@contextmanager
def index_connection(owner_home, filename, *, directory=('data',)):
    """在私有路径锁内短借连接；打开窗口内核对目录、单链接叶和新开的 SQLite FD。"""
    from ..io.sqlite_pool import open_budgeted_sqlite

    root = Path(owner_home).absolute()
    path = safe_path(safe_path(root, *directory), filename)
    ensure_private_dir(path.parent, canonical_root=root)
    with locked_json_path(path):
        safe_path(safe_path(root, *directory), filename)
        if not path.exists():
            write_text_atomic_beneath(root, (*directory, filename), '')
        parent = open_directory_beneath(root, directory, require_dir_fd=True) if _supports_dir_fd() else None

        def path_witness():
            require_plain_sqlite_files(path, beneath=root)
            parent_info = path.parent.lstat()
            if parent is not None:
                opened = os.fstat(parent)
                if (opened.st_dev, opened.st_ino) != (parent_info.st_dev, parent_info.st_ino):
                    raise PermissionError('DATASOURCE_SQLITE_PATH_REPLACED')
            info = (os.stat(filename, dir_fd=parent, follow_symlinks=False)
                    if parent is not None else path.lstat())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError('运行投影库必须是单链接普通文件')
            return (parent_info.st_dev, parent_info.st_ino, info.st_dev, info.st_ino,
                    info.st_mode, info.st_ctime_ns)

        def private_parent_witness():
            chain = (root, *(root.joinpath(*directory[:depth]) for depth in range(1, len(directory) + 1)))
            stamps = []
            for component in chain:
                info = component.lstat()
                if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
                    return None
                stamps.append((info.st_dev, info.st_ino, info.st_ctime_ns))
            return tuple(stamps)

        before, available, private_before = None, (), None

        def observe_before_connect():
            nonlocal before, available, private_before
            current = path_witness()
            if before is not None and current != before:
                raise PermissionError('DATASOURCE_SQLITE_PATH_REPLACED')
            before = current
            if os.name == 'posix':
                private_before = private_parent_witness()
                first = lowest_free_descriptor()
                available = (() if first is None else
                             tuple(fd for fd in range(first, first + 8) if _fd_identity(fd) is None))

        try:
            for retry_on_churn in (True, True, False):
                with closing(open_budgeted_sqlite(path, path.as_uri() + '?mode=rw', uri=True,
                                                  timeout=5, before_connect=observe_before_connect)) as connection:
                    if path_witness() != before:
                        raise PermissionError('DATASOURCE_SQLITE_PATH_REPLACED')
                    if os.name == 'posix' and not any(_fd_identity(fd) == before[2:4] for fd in available):
                        # Unix VFS 可能借用既有 FD。同级写入可推进私有目录的 ctime，
                        # 关闭本次未验连接后重新取证，只有独立通过校验的一次打开才能执行 SQL。
                        private_after = private_parent_witness()
                        if private_before is None or private_after != private_before:
                            if (retry_on_churn and private_before and private_after
                                    and all(left[:2] == right[:2]
                                            for left, right in zip(private_before, private_after, strict=True))):
                                continue
                            raise BlockingIOError(
                                'WORKFLOW_PROJECTION_SQLITE_OPEN_WITNESS_CHANGED: '
                                'workflow projection SQLite opening witness changed；'
                                '本次连接未执行 SQL。请核验原运行记录后从已保存的状态继续。')
                    connection.row_factory = sqlite3.Row
                    with connection:
                        yield connection
                    return
        finally:
            if parent is not None:
                os.close(parent)


def _fd_identity(descriptor):
    try:
        info = os.fstat(descriptor)
    except OSError:
        return None
    return info.st_dev, info.st_ino


# LLM: 批次只计正式未ACK叶；旧迁移可越过未发表临时名称，但不读或删除它们，所有FD均关闭。
# 函数用途: 取得至多一批正式旧输入名称，不让崩溃临时叶饿死迁移。
def pending_names(owner_home, parts, batch_size):
    if not _supports_dir_fd():
        try:
            parent = _verify_directory_beneath(Path(owner_home), parts)
            with os.scandir(parent) as entries:
                names = (entry.name for entry in entries
                         if not (entry.name.startswith('.') and '.tmp-' in entry.name))
                return list(islice(names, batch_size))
        except FileNotFoundError:
            return []
    try:
        parent = open_directory_beneath(owner_home, parts)
    except FileNotFoundError:
        return []
    try:
        with os.scandir(parent) as entries:
            names = (entry.name for entry in entries
                     if not (entry.name.startswith('.') and '.tmp-' in entry.name))
            return list(islice(names, batch_size))
    finally:
        os.close(parent)


# LLM: SQLite待发表行先于canonical提交，投影晚于提交；投影失败既不阻塞也不否认规范提交，只有commit()异常外抛。
# 函数用途: 包围一次 run.json 写入，并在规范提交后发布可重放的索引行。
def commit_run(owner_home, value, commit):
    run_id = value['workflow_run_id']
    safe_path(owner_home, run_id)
    index = RunListIndex(owner_home)
    marked = _projection_step(index.mark_pending, run_id)
    commit()
    published = _projection_step(index.publish_rows, [value]) and _projection_step(index.ack_pending, run_id)
    # 既无耐久待发表行也无确认发布时，投影可能停在旧状态；失效后下次连接从规范运行目录重建。
    if not marked and not published:
        _invalidate_projection(owner_home, 'workflow_run_index.sqlite3')


# LLM: fn为RunListIndex单参绑定方法；非忙碌的SQLite库错误按损坏处理并就地失效，忙碌只等下一次重放。
# 函数用途: 执行一个投影步骤并只回报成败，不让派生投影错误外抛。
def _projection_step(fn, argument):
    try:
        fn(argument)
    except sqlite3.DatabaseError as exc:
        if getattr(exc, 'sqlite_errorcode', 0) & 0xFF not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            _invalidate_projection(fn.__self__.owner_home, 'workflow_run_index.sqlite3')
        return False
    except (OSError, ValueError, sqlite3.Error):
        return False
    return True


# LLM: 与连接持同一投影锁，删除时没有协作连接打开该库；只删本库及SQLite附属叶，失败不影响已完成的规范提交。
# 函数用途: 丢弃一个派生投影，使下一次连接以user_version=0重新初始化并回填。
def _invalidate_projection(owner_home, filename):
    root = Path(owner_home).absolute()
    try:
        path = safe_path(root, 'data', filename)
        with locked_json_path(path):
            safe_path(root, 'data', filename)
            for suffix in ('', '-wal', '-shm', '-journal'):
                path.with_name(path.name + suffix).unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


class WorkflowArtifactLocatorIncomplete(ValueError):
    """派生定位尚未覆盖，不能据此否认仍可能存在的规范归档。"""

    error_code = 'WORKFLOW_ARTIFACT_RUN_LOCATOR_INCOMPLETE'


class WorkflowRunIndexRecoveryPending(HostAPIError, RuntimeError):
    """覆盖尚未完成是明确的可重试观察状态，不把锁忙变成空列表。"""

    error_code = 'WORKFLOW_RUN_INDEX_RECOVERY_PENDING'

    def __init__(self, busy_rows):
        super().__init__(self.error_code, 503, message='运行列表投影尚未恢复完整；规范运行未修改，部分投影可能已推进。'
            '请先按准确run_id读取快照，稍后再查询列表，不要重启或重做工作流。')
        self.details = {'coverage': 'partial', 'busy_rows': busy_rows, 'canonical_writes': False,
            'projection_may_have_advanced': True,
            'recommended_action': 'wait_for_local_progress',
            'recovery_hint': '按准确run_id读取原子快照；稍后重试列表，不要重新执行工作流'}


def _legacy_run_directory(owner_home, name):
    """旧迁移只接收合法的真实目录，忽略系统叶和链接，不删除任何规范文件。"""
    try:
        path = safe_path(owner_home, 'data', 'workflow_runs', name)
    except ValueError:
        return False
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def _legacy_run_name(name):
    """与运行路径共用编号规则；初始化和余集读取不逐目录stat。"""
    try:
        safe_path_part(name)
        return True
    except ValueError:
        return False


def _normalize_wf_id(value):
    from ..assets.workflow_store import normalize_workflow_asset_id

    return str(normalize_workflow_asset_id(value) or '')


def _row_is_open_reference(row):
    from .run_store import _TERMINAL_RUN_STATUSES, _decode_run, _is_blocking_workflow_run

    status = str(row.get('status') or '')
    if status not in _TERMINAL_RUN_STATUSES:
        return True
    required = ('workflow_run_id', 'workflow_id', 'owner_id', 'trigger_kind', 'status', 'started_at', 'ended_at', 'duration_ms')
    if all(key in row for key in required):
        return _is_blocking_workflow_run(_decode_run(row))
    return False


def _open_reference_schema(conn):
    has_scan = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='open_ref_scan'"
    ).fetchone() is not None
    conn.execute(
        'CREATE TABLE IF NOT EXISTS open_ref_runs('
        'run_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, revision INTEGER NOT NULL)'
    )
    conn.execute('CREATE INDEX IF NOT EXISTS open_ref_workflow ON open_ref_runs(workflow_id, run_id)')
    conn.execute(
        'CREATE TABLE IF NOT EXISTS open_ref_scan('
        'singleton INTEGER PRIMARY KEY CHECK(singleton=1), '
        'after_run_id TEXT NOT NULL, complete INTEGER NOT NULL)'
    )
    if not has_scan:
        has_runs = conn.execute('SELECT 1 FROM runs LIMIT 1').fetchone() is not None
        conn.execute(
            "INSERT INTO open_ref_scan VALUES(1,'',?) ON CONFLICT(singleton) DO NOTHING",
            (0 if has_runs else 1,),
        )


def _artifact_locator_schema(conn, version):
    if version < 3:
        conn.execute('CREATE TABLE IF NOT EXISTS artifact_run_keys('
                     'run_key TEXT NOT NULL, run_id TEXT NOT NULL, PRIMARY KEY(run_key,run_id))')
    if version < 4:
        conn.execute('CREATE TABLE IF NOT EXISTS artifact_key_scan('
                     'singleton INTEGER PRIMARY KEY CHECK(singleton=1), '
                     'after_run_id TEXT NOT NULL, complete INTEGER NOT NULL)')
        # 旧版本可能重建了空keymap却留下v4完成游标；它不再是本次迁移的覆盖证明。
        conn.execute("INSERT INTO artifact_key_scan VALUES(1,'',0) ON CONFLICT(singleton) "
                     "DO UPDATE SET after_run_id='',complete=0")
        conn.execute('PRAGMA user_version=4')


def _run_keyset_cursor(value):
    if value is None:
        return None
    if (not isinstance(value, (tuple, list)) or len(value) != 2
            or type(value[0]) not in (float, int) or not isinstance(value[1], str) or not value[1]):
        raise ValueError('游标须包含有限排序时间和运行 ID')
    try:
        finite = math.isfinite(value[0])
    except OverflowError:
        finite = False
    if not finite:
        raise ValueError('游标须包含有限排序时间和运行 ID')
    return value[0], value[1]


def _consumer_schema(conn, version):
    if version < 5:
        conn.execute('CREATE TABLE IF NOT EXISTS reference_source_cursor('
                     'source_id TEXT PRIMARY KEY, cursor TEXT NOT NULL, '
                     'coverage_generation TEXT NOT NULL, updated_at REAL NOT NULL)')
        conn.execute('CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        rebuilt_at = time.time()
        conn.execute(
            "INSERT INTO meta(key,value) VALUES('reference_source_cursor',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps({'generation': str(rebuilt_at), 'coverage': 'partial', 'rebuilt_at': rebuilt_at}),),
        )
        conn.execute('PRAGMA user_version=5')


def _advance_artifact_keys(conn):
    """仅在已有runs主键上推进32行，游标与映射同事务；不枚举运行目录或扫描全表。"""
    from .run_artifacts import workflow_artifact_run_key

    cursor, complete = conn.execute('SELECT after_run_id,complete FROM artifact_key_scan WHERE singleton=1').fetchone()
    if complete:
        return
    rows = conn.execute('SELECT run_id FROM runs WHERE run_id>? ORDER BY run_id LIMIT 32', (cursor,)).fetchall()
    for row in rows:
        if len(row[0]) > 64:
            conn.execute('INSERT OR IGNORE INTO artifact_run_keys VALUES(?,?)',
                         (workflow_artifact_run_key(row[0]), row[0]))
    conn.execute('UPDATE artifact_key_scan SET after_run_id=?,complete=? WHERE singleton=1',
                 (rows[-1][0] if rows else cursor, int(len(rows) < 32)))


# LLM: 四种过滤各用覆盖索引，负时间与 run_id 构成稳定 keyset；不持 SQLite 锁再等待运行锁。
# 类用途: 维护运行候选页、未迁移目录游标与 canonical 提交的恢复入口。
class RunListIndex:
    # LLM: 构造不触盘，不扫描；实际初始化在短连接的第一次事务内完成。
    # 函数用途: 绑定一个可信 Owner 根。
    def __init__(self, owner_home):
        self.owner_home = Path(owner_home).absolute()

    # LLM: 旧目录只在初次初始化登记名称，逐批读正文；游标队列与投影同库提交以支持重启。
    # 函数用途: 打开并初始化当前 Owner 的列表投影。
    @contextmanager
    def connection(self):
        with index_connection(self.owner_home, 'workflow_run_index.sqlite3') as conn:
            version = conn.execute('PRAGMA user_version').fetchone()[0]
            if version == 0:
                conn.executescript('''
                    CREATE TABLE IF NOT EXISTS runs(run_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL,
                        status TEXT NOT NULL, sort_time REAL NOT NULL, revision INTEGER NOT NULL);
                    CREATE INDEX IF NOT EXISTS runs_time ON runs(sort_time, run_id);
                    CREATE INDEX IF NOT EXISTS runs_workflow_time ON runs(workflow_id, sort_time, run_id);
                    CREATE INDEX IF NOT EXISTS runs_status_time ON runs(status, sort_time, run_id);
                    CREATE INDEX IF NOT EXISTS runs_workflow_status_time ON runs(workflow_id, status, sort_time, run_id);
                    CREATE TABLE IF NOT EXISTS legacy(run_id TEXT PRIMARY KEY);
                ''')
                names = list_names_beneath(self.owner_home, ('data', 'workflow_runs'))
                conn.executemany('INSERT OR IGNORE INTO legacy VALUES(?)',
                    ((name,) for name in names if _legacy_run_name(name)))
            if version < 2:
                conn.execute('CREATE TABLE IF NOT EXISTS pending(run_id TEXT PRIMARY KEY)')
                conn.execute('PRAGMA user_version=2')
            _artifact_locator_schema(conn, version)
            _open_reference_schema(conn)
            _consumer_schema(conn, version)
            yield conn

    # LLM: 待发表队列用主键索引，不把原子写临时文件当作未确认规范提交。
    # 函数用途: 在规范写前持久登记本运行，失败时不得继续提交正文。
    def mark_pending(self, run_id):
        with self.connection() as conn:
            conn.execute('INSERT OR IGNORE INTO pending VALUES(?)', (run_id,))

    # LLM: 调用方持相应run锁，发布当前规范值后才删除待发表行。
    # 函数用途: 幂等确认一个已发表的运行候选。
    def ack_pending(self, run_id):
        with self.connection() as conn:
            conn.execute('DELETE FROM pending WHERE run_id=?', (run_id,))

    # LLM: SQL在主键队列上应用LIMIT，不枚举临时叶或已完成历史。
    # 函数用途: 取得一批准确未确认的运行身份。
    def pending_ids(self, limit=32):
        with self.connection() as conn:
            return [row[0] for row in conn.execute('SELECT run_id FROM pending ORDER BY run_id LIMIT ?', (limit,))]

    # LLM: 业务 revision 决定新旧；同 revision 的私有占位更新不改变筛选键；不读步骤。
    # 函数用途: 在一个短事务内发布已核验的规范行并推进相应回填游标。
    def publish_rows(self, rows):
        with self.connection() as conn:
            for row in rows:
                run_id = row['workflow_run_id']
                rev = row.get('revision', 0)
                existing = conn.execute('SELECT revision FROM runs WHERE run_id=?', (run_id,)).fetchone()
                conn.execute('''INSERT INTO runs VALUES(?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET
                    workflow_id=excluded.workflow_id, status=excluded.status,
                    sort_time=excluded.sort_time, revision=excluded.revision
                    WHERE excluded.revision >= runs.revision''',
                    (run_id, row['workflow_id'], row['status'], -row['started_at'], rev))
                if existing is None or rev >= existing[0]:
                    if _row_is_open_reference(row):
                        conn.execute(
                            '''INSERT INTO open_ref_runs(run_id, workflow_id, revision) VALUES(?,?,?)
                               ON CONFLICT(run_id) DO UPDATE SET
                               workflow_id=excluded.workflow_id, revision=excluded.revision
                               WHERE excluded.revision >= open_ref_runs.revision''',
                            (run_id, _normalize_wf_id(row['workflow_id']), rev),
                        )
                    else:
                        conn.execute('DELETE FROM open_ref_runs WHERE run_id=? AND revision <= ?', (run_id, rev))
                conn.execute('DELETE FROM legacy WHERE run_id=?', (run_id,))
                if len(run_id) > 64:
                    from .run_artifacts import workflow_artifact_run_key
                    conn.execute('INSERT OR IGNORE INTO artifact_run_keys VALUES(?,?)',
                                 (workflow_artifact_run_key(run_id), run_id))
            _advance_artifact_keys(conn)

    @property
    def path(self):
        return self.owner_home / 'data' / 'workflow_run_index.sqlite3'

    @contextmanager
    def _readonly(self, *, timeout=1.0):
        from ..io.sqlite_pool import open_budgeted_sqlite
        require_plain_sqlite_files(self.path, beneath=self.owner_home)
        with closing(open_budgeted_sqlite(self.path, sqlite_readonly_probe_uri(self.path), uri=True, timeout=timeout)) as conn:
            conn.execute('BEGIN')
            yield conn

    def status_page(self, workflow_id, statuses, *, after, limit):
        """每个状态只读取一个 keyset 前缀，以同一个 SQLite 快照合并和排序。"""
        with self._readonly(timeout=0) as conn:
            version = conn.execute('PRAGMA user_version').fetchone()[0]
            if version < 2:
                return [], True
            queries, values = [], []
            for status in statuses:
                sql, args = self.query(workflow_id, status, after=after, limit=limit)
                queries.append('SELECT * FROM (' + sql + ')')
                values.extend(args)
            sql = ' UNION ALL '.join(queries) + ' ORDER BY sort_time,run_id LIMIT ?'
            incomplete = self._index_incomplete(conn)
            return list(conn.execute(sql, (*values, limit))), incomplete

    @staticmethod
    def _index_incomplete(conn):
        return (conn.execute('SELECT 1 FROM pending LIMIT 1').fetchone() is not None
                or conn.execute('SELECT 1 FROM legacy LIMIT 1').fetchone() is not None)

    def health_page(self, workflow_id, *, after, limit):
        """健康视图读取同一代索引，缺少迁移只报告待恢复。"""
        with self._readonly() as conn:
            if conn.execute('PRAGMA user_version').fetchone()[0] < 2:
                return [], True
            return self._health_page(conn, workflow_id, after, limit)

    def _health_page(self, conn, workflow_id, after, limit):
        sql, args = self.query(workflow_id, after=after, limit=limit)
        return [tuple(row) for row in conn.execute(sql, args)], self._index_incomplete(conn)

    def report_candidates(self, *, settled_statuses, referenced_ids, limit):
        """在现有投影内分配样本窗口；同一事务持久化最后发出的候选键。"""
        with self.connection() as conn:
            if not conn.in_transaction:
                conn.execute('BEGIN IMMEDIATE')
            active = {row[0] for row in conn.execute('SELECT run_id FROM pending')}
            incomplete = conn.execute('SELECT 1 FROM legacy LIMIT 1').fetchone() is not None
            # 每次 seek 跳过整个状态区间，已终结历史只访问固定数量的区间端点。
            status = conn.execute('SELECT status FROM runs ORDER BY status LIMIT 1').fetchone()
            while status is not None:
                current = status[0]
                if current not in settled_statuses:
                    active.update(row[0] for row in conn.execute('SELECT run_id FROM runs WHERE status=?', (current,)))
                status = conn.execute('SELECT status FROM runs WHERE status>? ORDER BY status LIMIT 1',
                                      (current,)).fetchone()

            direct = set()
            bind_limit = conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
            for start in range(0, len(referenced_ids), bind_limit):
                ids = referenced_ids[start:start + bind_limit]
                placeholders = ','.join('?' for _ in ids)
                direct.update(row[0] for row in conn.execute(
                    f'SELECT run_id FROM runs WHERE run_id IN ({placeholders})', ids))

            cursor = conn.execute("SELECT value FROM meta WHERE key='settled_cursor'").fetchone()
            try:
                after = _run_keyset_cursor(json.loads(cursor[0])) if cursor else None
            except (ValueError, TypeError):
                after = None

            def window(bound, size):
                matches = []
                for current in settled_statuses:
                    sql, args = self.query(status=current, after=bound, limit=size)
                    matches.extend((row[1], row[0]) for row in conn.execute(sql, args))
                return sorted(matches)[:size]

            page = window(after, limit)
            if after is not None and len(page) < limit:
                page.extend(key for key in window(None, limit - len(page)) if key <= after)
            if page:
                conn.execute("INSERT INTO meta(key,value) VALUES('settled_cursor',?) "
                             "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(page[-1]),))
            return active, direct, [run_id for _, run_id in page], incomplete

    def reference_cursor(self, source_id):
        with self.connection() as conn:
            row = conn.execute('SELECT coverage_generation,cursor FROM reference_source_cursor WHERE source_id=?',
                               (source_id,)).fetchone()
            return tuple(row) if row else None

    def advance_reference_cursor(self, source_id, *, previous, generation, cursor, now):
        with self.connection() as conn:
            if not conn.in_transaction:
                conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT coverage_generation,cursor FROM reference_source_cursor WHERE source_id=?',
                               (source_id,)).fetchone()
            if (tuple(row) if row else None) != previous:
                return False
            conn.execute(
                'INSERT INTO reference_source_cursor(source_id,cursor,coverage_generation,updated_at) VALUES(?,?,?,?) '
                'ON CONFLICT(source_id) DO UPDATE SET cursor=excluded.cursor, '
                'coverage_generation=excluded.coverage_generation, updated_at=excluded.updated_at',
                (source_id, cursor, generation, now),
            )
            return True

    def open_reference_probe(self, target_id, *, active_statuses, limit=100):
        """有界读取开放引用候选、待发布标记与未迁移队列，禁止做全历史扫描。"""
        norm_target = _normalize_wf_id(target_id)
        q_ids = tuple(dict.fromkeys([norm_target, f'workflow:{norm_target}']))
        status_tuple = tuple(active_statuses)
        placeholders_w = ','.join('?' for _ in q_ids)
        placeholders_s = ','.join('?' for _ in status_tuple)
        with self.connection() as conn:
            scan_row = conn.execute('SELECT complete FROM open_ref_scan WHERE singleton=1').fetchone()
            open_ref_complete = bool(scan_row and scan_row[0])
            pending_ids = [row[0] for row in conn.execute('SELECT run_id FROM pending ORDER BY run_id LIMIT ?', (limit + 1,))]
            legacy_ids = [row[0] for row in conn.execute('SELECT run_id FROM legacy ORDER BY run_id LIMIT ?', (limit + 1,))]
            open_candidates = [row[0] for row in conn.execute(
                f'SELECT run_id FROM open_ref_runs WHERE workflow_id IN ({placeholders_w}) ORDER BY run_id LIMIT ?',
                (*q_ids, limit + 1),
            )]
            status_candidates = [row[0] for row in conn.execute(
                f'SELECT run_id FROM runs WHERE workflow_id IN ({placeholders_w}) AND status IN ({placeholders_s}) LIMIT ?',
                (*q_ids, *status_tuple, limit + 1),
            )] if status_tuple else []
        truncated = (
            len(pending_ids) > limit
            or len(legacy_ids) > limit
            or len(open_candidates) > limit
            or len(status_candidates) > limit
        )
        candidates = list(dict.fromkeys([*open_candidates[:limit], *status_candidates[:limit]]))
        return {
            'open_ref_complete': open_ref_complete,
            'pending_ids': pending_ids[:limit],
            'legacy_ids': legacy_ids[:limit],
            'candidate_ids': candidates,
            'truncated': truncated,
        }

    def artifact_run_ids(self, run_key):
        """已有库有界自愈；未覆盖与缺索引返回unknown，由公开读取端映射可恢复503。"""
        path = safe_path(self.owner_home, 'data', 'workflow_run_index.sqlite3')
        if not path.is_file():
            raise WorkflowArtifactLocatorIncomplete('原运行定位索引缺失；等待普通运行列表维护重建，不能据此断言归档不存在')
        # 绝不调用会初始化旧目录的connection；GET只迁移已存在的私有runs索引。
        with index_connection(self.owner_home, path.name) as conn:
            version = conn.execute('PRAGMA user_version').fetchone()[0]
            if version < 2:
                raise WorkflowArtifactLocatorIncomplete('原定位索引尚未初始化；等待普通维护重建')
            _artifact_locator_schema(conn, version)
            _consumer_schema(conn, version)
            _advance_artifact_keys(conn)
            found = tuple(row[0] for row in conn.execute(
                'SELECT run_id FROM artifact_run_keys WHERE run_key=? LIMIT 2', (run_key,)))
            complete = conn.execute('SELECT complete FROM artifact_key_scan WHERE singleton=1').fetchone()[0]
            pending = conn.execute('SELECT 1 FROM pending LIMIT 1').fetchone()
            legacy = conn.execute('SELECT 1 FROM legacy LIMIT 1').fetchone()
        # 在连接事务提交之后报告未覆盖，避免抛异常把刚推进的游标也回滚。
        if not found and (not complete or pending is not None or legacy is not None):
            raise WorkflowArtifactLocatorIncomplete('原长运行定位仍在有界迁移；重读同一编号或等待普通维护推进')
        return found

    # LLM: SQL 选择有界窗口后关闭连接，运行锁与新发布可按原 run→index 顺序执行。
    # 函数用途: 读取尚未迁移的名称游标，limit=None 仅供迁移期精确合并余集。
    def legacy_ids(self, limit=None):
        with self.connection() as conn:
            query = 'SELECT run_id FROM legacy ORDER BY run_id'
            return [r[0] for r in conn.execute(query + (' LIMIT ?' if limit is not None else ''),
                                              (limit,) if limit is not None else ())
                    if _legacy_run_name(r[0])]

    # LLM: 每次最多修复固定批次，不在单次请求中修复全量旧正文；缺失 run 仅移除迁移项。
    # 函数用途: 让公开列表入口持续、可重启地推进旧历史回填。
    def backfill(self, store, batch_size=32):
        with self.connection() as conn:
            names = [row[0] for row in conn.execute('SELECT run_id FROM legacy ORDER BY run_id LIMIT ?', (batch_size,))]
        for name in names:
            if not _legacy_run_directory(self.owner_home, name):
                with self.connection() as conn:
                    conn.execute('DELETE FROM legacy WHERE run_id=?', (name,))
                continue
            # 原子行可独立观察；SQL既有revision比较阻止旧观察覆盖新行，不等待执行锁。
            try:
                data = store._read(name, 'run.json', concurrent_publication=True)
            except FileNotFoundError:
                with self.connection() as conn:
                    conn.execute('DELETE FROM legacy WHERE run_id=?', (name,))
                continue
            if data['workflow_run_id'] != name:
                raise ValueError('运行身份与目录不匹配')
            self.publish_rows([data])
        if len(names) < batch_size:
            self._advance_open_refs(store, batch_size=batch_size)

    def _advance_open_refs(self, store, *, batch_size=32):
        with self.connection() as conn:
            row = conn.execute('SELECT after_run_id,complete FROM open_ref_scan WHERE singleton=1').fetchone()
            if not row or row[1]:
                return
            cursor = row[0]
            names = [r[0] for r in conn.execute(
                'SELECT run_id FROM runs WHERE run_id>? ORDER BY run_id LIMIT ?', (cursor, batch_size),
            )]
        if not names:
            with self.connection() as conn:
                conn.execute('UPDATE open_ref_scan SET complete=1 WHERE singleton=1')
            return
        rows = []
        missing = []
        for name in names:
            try:
                data = store._read(name, 'run.json', concurrent_publication=True)
            except FileNotFoundError:
                missing.append(name)
                continue
            rows.append(data)
        with self.connection() as conn:
            for data in rows:
                run_id = data['workflow_run_id']
                rev = data.get('revision', 0)
                if _row_is_open_reference(data):
                    conn.execute(
                        '''INSERT INTO open_ref_runs(run_id, workflow_id, revision) VALUES(?,?,?)
                           ON CONFLICT(run_id) DO UPDATE SET
                           workflow_id=excluded.workflow_id, revision=excluded.revision
                           WHERE excluded.revision >= open_ref_runs.revision''',
                        (run_id, _normalize_wf_id(data['workflow_id']), rev),
                    )
                else:
                    conn.execute('DELETE FROM open_ref_runs WHERE run_id=? AND revision <= ?', (run_id, rev))
            for name in missing:
                conn.execute('DELETE FROM open_ref_runs WHERE run_id=?', (name,))
            conn.execute(
                'UPDATE open_ref_scan SET after_run_id=?,complete=? WHERE singleton=1 AND after_run_id=?',
                (names[-1], int(len(names) < batch_size), cursor),
            )

    # LLM: marker只定位原运行；短锁内发布并ACK，忙时保留marker，旧快照不得覆盖新revision。
    # 函数用途: 恢复 canonical 已提交但尚未确认的索引发布。
    def replay(self, store, batch_size=32):
        from .run_store import _RunBusy

        busy_rows = 0
        for run_id in self.pending_ids(batch_size):
            try:
                # ACK仍与canonical写互斥；忙时保留marker，不等整段脚本或LLM。
                with store._lock(run_id, blocking=False):
                    try:
                        data = store._read(run_id, 'run.json', concurrent_publication=True)
                    except FileNotFoundError:
                        data = None
                    if data is not None:
                        if data['workflow_run_id'] != run_id:
                            raise ValueError('运行身份与目录不匹配')
                        self.publish_rows([data])
                    self.ack_pending(run_id)
            except _RunBusy:
                busy_rows += 1
                continue
        # 大于一批的错误积压不能伪装成完整列表；下一请求继续有界推进同一 inbox。
        if self.pending_ids(1):
            raise WorkflowRunIndexRecoveryPending(busy_rows)

    # LLM: 条件只由明确字段组成，动态 SQL 仅拼固定片段；同时间按目录名称升序匹配锚点稳定排序。
    # 函数用途: 为四类过滤构造索引范围查询和后继 keyset。
    def query(self, workflow_id=None, status=None, *, after=None, limit=51):
        predicates, args = [], []
        for column, value in (('workflow_id', workflow_id), ('status', status)):
            if value is not None:
                predicates.append(column + '=?')
                args.append(value)
        if after is not None:
            predicates.append('(sort_time,run_id) > (?,?)')
            args.extend(after)
        index = ('runs_workflow_status_time' if workflow_id is not None and status is not None else
                 'runs_workflow_time' if workflow_id is not None else
                 'runs_status_time' if status is not None else 'runs_time')
        sql = 'SELECT run_id,sort_time FROM runs INDEXED BY ' + index
        if predicates:
            sql += ' WHERE ' + ' AND '.join(predicates)
        return sql + ' ORDER BY sort_time,run_id LIMIT ?', (*args, limit)

    # LLM: 只返回候选标识，消费者必须读 canonical 验证；多取一行用于 keyset 续页。
    # 函数用途: 取得一页有界运行候选。
    def page(self, workflow_id=None, status=None, *, after=None, limit=51):
        sql, args = self.query(workflow_id, status, after=after, limit=limit)
        with self.connection() as conn:
            return [(row['run_id'], row['sort_time']) for row in conn.execute(sql, args)]
