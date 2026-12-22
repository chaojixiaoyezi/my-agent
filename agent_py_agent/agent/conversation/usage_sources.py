"""用量目录的可重建来源投影；canonical JSONL/分段仍拥有事件及费用事实。

写者先使原事件索引提交，再更新来源时间界。旧库存只由显式有界prepare迁移；
只读范围查询既不创建数据库，也不列举全部历史线程。
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..common import nofollow_fs
from ..common.json_io import locked_json_path, write_private_json_file_atomic_unlocked
from ..common.nofollow_fs import ensure_private_dir, read_bytes_beneath, unlink_file_beneath
from ..io.sqlite_scope import connect_projection_sqlite, scoped_connection
from ..path_access_policy import owner_home_containing
from .observation_index import _identity, _stat_identity
from .projection_sqlite import close_failed_factory, readonly_rows
from .session_list_index import _projection_ddl_current, _remember_projection_ddl
from .store_io import safe_file_stem


@dataclass(frozen=True, slots=True)
class UsageIntent:
    token: str
    thread_id: str
    before_stamp: object
    store: object
    epoch: int | None = None
    # 写者在原账本锁内、自身目录变更结束后记录的目录身份；None 时沿用排空时观察。
    after_stamp: object = None


@dataclass(slots=True)
class _Visit:
    due: float | None = None
    retry_at: float = 0.0
    owner_retry_at: float = 0.0
    valid: bool = True


class UsageSourcePaths:
    """与排空者共用原路径锁。这里只合并维护邀约，不签发索引完整性。"""

    lock = threading.Lock()
    _visits: OrderedDict[Path, _Visit] = OrderedDict()
    _anchors: OrderedDict[Path, Path] = OrderedDict()
    _observations: OrderedDict[tuple[Path, str], tuple[_Visit, object]] = OrderedDict()
    # 每个 owner 两个入口；淘汰或重启后仍走原有界冷发现。
    _limit = 32_768
    _safety_seconds = 300.0
    _next_safety = 0.0
    _next_slot = 0.0
    _spacing = 0.25
    _max_delay = 60.0

    @classmethod
    def reset_after_fork(cls) -> None:
        cls.lock = threading.Lock()
        cls._visits = OrderedDict()
        cls._anchors = OrderedDict()
        cls._observations = OrderedDict()
        cls._next_safety = 0.0
        cls._next_slot = 0.0

    @classmethod
    def _key(cls, path: Path) -> Path:
        # 调度键只解析已知布局的宿主根。受管子目录仍由原 nofollow 入口核验，不用键做 I/O。
        absolute = Path(os.path.abspath(path))
        parts = absolute.parts
        for pos in range(len(parts) - 3, 0, -1):
            if parts[pos] != 'owners':
                continue
            anchor = Path(*parts[:pos])
            with cls.lock:
                resolved = cls._anchors.get(anchor)
            if resolved is None:
                if owner_home_containing(absolute, anchor) is None:
                    continue
                try:
                    resolved = anchor.resolve(strict=False)
                except (OSError, RuntimeError):
                    return absolute
                with cls.lock:
                    resolved = cls._anchors.setdefault(anchor, resolved)
                    if len(cls._anchors) > cls._limit:
                        cls._anchors.popitem(last=False)
            return absolute if resolved == anchor else resolved.joinpath(*parts[pos:])
        return absolute

    @classmethod
    def dirty(cls, directory: Path) -> None:
        # 直接目录位于 owner/conversations，工作区目录位于 workspaces/<name>/conversations。
        # 发表后才失效。并发扫描即使随后完成，也不能给已移除的入口补回旧结果。
        base = cls._key(directory).parent.parent
        with cls.lock:
            for key in (base, base.parent):
                visit = cls._visits.pop(key, None)
                if visit is not None:
                    visit.valid = False

    @classmethod
    def observed(cls, directory: Path, kind: str, value: object) -> None:
        # 只消费读写路径已取得的事实，空闲拍不另探库或逐个工作区复核。
        path = cls._key(directory)
        base = path.parent.parent
        key = path, kind
        with cls.lock:
            visit = cls._visits.get(base) or cls._visits.get(base.parent)
            if visit is None or not visit.valid:
                return
            previous = cls._observations.get(key)
            if previous is not None and previous[0] is visit:
                if previous[1] != value:
                    visit.valid = False
            elif visit.due is not None or value is None:
                # 旧一轮没有该目录的证据，不能用新观察替它背书。
                visit.valid = False
            else:
                cls._observations[key] = visit, value
                cls._observations.move_to_end(key)
                if len(cls._observations) > 2 * cls._limit:
                    _, (expired, _) = cls._observations.popitem(last=False)
                    expired.valid = False

    @classmethod
    def owner_retry_at(cls, owner: Path, current: float) -> float:
        # 只有存活的本进程预约才能推迟维护。重启、通知或时钟回拨时交还正常续作。
        key = cls._key(owner)
        with cls.lock:
            visit = cls._visits.get(key)
            if visit is not None and visit.valid and current < visit.owner_retry_at <= current + cls._max_delay:
                return visit.owner_retry_at
            return current

    @classmethod
    def visit(cls, owner: Path, workspaces: Path, *, continuing: bool, now: float,
              requested_at: float = 0.0) -> tuple[_Visit | None, str | None]:
        keys = cls._key(owner), cls._key(workspaces)
        with cls.lock:
            current = cls._visits.get(keys[0])
            if current is None or not current.valid or current is not cls._visits.get(keys[1]):
                current = None
            if continuing:
                # 续片若丢失开头的观察（重启、淘汰或已有新写者），只续原游标，不缓存为新一轮完成。
                return (current if current is not None and current.due is None else None), None
            if current is not None and current.due is not None:
                if now < current.due:
                    return None, "settled"
                if now < current.retry_at:
                    return None, "paced"
                if now < cls._next_safety:
                    # 同批到期者各领一次复核时隙，不让每个 owner 在每拍争第一个位置。
                    # 迟到时仍服从实际开工间隔；失效/弃用的预约至多影响一分钟。
                    current.retry_at = min(max(cls._next_safety, cls._next_slot), now + cls._max_delay)
                    current.owner_retry_at = requested_at + (current.retry_at - now)
                    cls._next_slot = current.retry_at + cls._spacing
                    return None, "paced"
                cls._next_safety = now + cls._spacing
            visit = _Visit()
            for key in keys:
                cls._visits[key] = visit
                cls._visits.move_to_end(key)
                if len(cls._visits) > cls._limit:
                    cls._visits.popitem(last=False)
            return visit, None

    @classmethod
    def finished(cls, visit: _Visit, now: float) -> None:
        with cls.lock:
            visit.due = now + cls._safety_seconds


class _InstallMeta:
    """批内先推进原有元数据，待整批完成时写回同一事务。"""

    def __init__(self, conn):
        rows = conn.execute(
            "SELECT key,value FROM meta WHERE key IN ('epoch','scan','complete','stamp','generation')"
        )
        self.original = dict(rows)
        self.epoch = int(self.original.get('epoch', '0'))
        self.scan = json.loads(self.original.get('scan', '{}'))
        self.complete = self.original.get('complete') == '1'
        self.stamp = self.original.get('stamp', '')
        self.generation = int(self.original.get('generation', '0'))
        self._observed_for = None
        self._observed_stamp = None

    def observe_stamp(self, index, before_stamp):
        # 相同写前身份共享一次观察。目录后来变化时，覆盖读取仍以实时身份核验。
        if self._observed_stamp is None or self._observed_for != before_stamp:
            self._observed_for = before_stamp
            self._observed_stamp = index.stamps()
        return self._observed_stamp

    def flush(self, conn):
        values = {'scan': _text(self.scan), 'complete': str(int(self.complete)),
                  'stamp': self.stamp, 'generation': str(self.generation)}
        updates = [(key, value) for key, value in values.items() if value != self.original.get(key)]
        conn.executemany('INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', updates)


def _stamp(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError('usage source directory is not a real directory')
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


def _text(value):
    return json.dumps(value, separators=(',', ':'))


def _valid_token(token):
    return type(token) is str and len(token) == 32 and all(ch in '0123456789abcdef' for ch in token)


class UsageSourcePlan:
    """只保存已核代次与时间范围，重读时仍须核完整性及每源canonical版本。"""
    def __init__(self, index, since, until, generation):
        self.index, self.since, self.until, self.generation = index, since, until, generation

    def rows(self):
        with self.index.read_connection() as conn:
            self.index.require_complete(conn, self.generation)
            cursor = conn.execute('SELECT thread_id,revision FROM sources WHERE maximum>=? AND minimum<? '
                                  'ORDER BY maximum,thread_id', (self.since, self.until))
            while True:
                rows = cursor.fetchmany(128)
                if not rows:
                    break
                for row in rows:
                    yield row['thread_id'], tuple(json.loads(row['revision']))
            self.index.require_complete(conn, self.generation)


class UsageSourceIndex:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.path = self.directory.parent / ('.' + self.directory.name + '_sources') / 'sources.sqlite3'
        self.pending_directory = self.path.parent / 'pending'
        self.quarantine_directory = self.path.parent / 'quarantine'
        self._needs_prepare = False
        self._name_limit = None

    def stamps(self):
        try:
            pending = _stamp(self.pending_directory)
            stamp = _text((_stamp(self.directory), _stamp(self.directory / 'archive'), pending[:2] if pending else None))
        except (OSError, ValueError):
            UsageSourcePaths.dirty(self.directory)
            raise
        UsageSourcePaths.observed(self.directory, 'stamp', stamp)
        return stamp

    def _database_identity(self):
        try:
            identity = _identity(self.path)
        except (OSError, ValueError):
            UsageSourcePaths.dirty(self.directory)
            raise
        UsageSourcePaths.observed(self.directory, 'database', identity[:2] if identity else None)
        return identity

    def _projection_rebuild_proof(self):
        """EX重建只允许绑定仍存在的canonical来源；新投影仍须prepare，不能把丢源变空完整。"""
        UsageSourcePaths.dirty(self.directory)
        directory = _stamp(self.directory)
        if directory is None:
            return None
        return {'directory': directory, 'archive': _stamp(self.directory / 'archive'),
                'pending': _stamp(self.pending_directory)}

    # LLM: 只在写者锁内由 write_connection 调用。连接级 PRAGMA 每条物理连接设一次；S3-2：同一 inode 的建表已在
    #   本进程提交且 schema_version 未变时跳过全部 CREATE（与列表投影同一记忆，键带 kind 区分）。建表与
    #   schema_version 读取在同一写事务内完成，提交成功后才记忆；换 inode、删库重建或他处改表都重新走原 DDL。
    # 函数用途: 打开来源投影写连接并保证表结构存在。
    def _open(self):
        # S3-10h：工厂里的设置固定，BEGIN IMMEDIATE 在 write_connection 的借用处执行，可在作用域里复用。
        conn = connect_projection_sqlite(self.path, timeout=0.0, reusable=True)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA synchronous=FULL')
            conn.execute('PRAGMA cache_size=-1024')
            try:
                info = self.path.lstat()
                key = (str(self.path), info.st_dev, info.st_ino, 'usage_sources')
            except OSError:
                key = None
            UsageSourcePaths.observed(self.directory, 'database', key[1:3] if key else None)
            if not _projection_ddl_current(key, conn.execute('PRAGMA schema_version').fetchone()[0]):
                conn.execute('BEGIN IMMEDIATE')
                conn.execute('CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
                conn.execute('CREATE TABLE IF NOT EXISTS sources(thread_id TEXT PRIMARY KEY,minimum REAL,maximum REAL,'
                             'revision TEXT NOT NULL,complete INTEGER NOT NULL,epoch INTEGER NOT NULL)')
                conn.execute('CREATE INDEX IF NOT EXISTS sources_window ON sources(maximum,thread_id)')
                conn.execute('CREATE INDEX IF NOT EXISTS sources_incomplete ON sources(thread_id) WHERE complete=0')
                conn.execute('CREATE INDEX IF NOT EXISTS sources_epoch ON sources(epoch,thread_id)')
                version = conn.execute('PRAGMA schema_version').fetchone()[0]
                conn.commit()
                _remember_projection_ddl(key, version)
            return conn
        except BaseException as error:
            close_failed_factory(conn, error, assign=object.__setattr__)
            raise

    # LLM: 只在跨进程写锁内借连接；BEGIN IMMEDIATE 与提交/回滚都在借用处，S3-11a 停放复用的连接因此与新开等价。
    # 函数用途: 借出来源投影的写连接并在一次写事务里提交。
    @contextmanager
    def write_connection(self, *, deadline_s=None, committed_tokens=(), pending_fd=None, isolated_tokens=()):
        ensure_private_dir(self.path.parent)
        options = {} if deadline_s is None else {'deadline_s': deadline_s}
        with locked_json_path(self.path, blocking=False, **options):
            if not self.path.exists():
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
                os.close(fd)
            self._database_identity()
            # S3-11a：事务在借用处开启、工厂超时固定，物理连接可跨线程停放复用。
            with scoped_connection(self.path, False, self._open, rebuild_projection=self._projection_rebuild_proof,
                                   admission_wait_seconds=0.0, shared="usage_sources.write") as conn:
                conn.execute('BEGIN IMMEDIATE')
                try:
                    yield conn
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
                if committed_tokens:
                    self._unlink_committed_tokens(committed_tokens, parent=pending_fd)
                if isolated_tokens:
                    self._quarantine_tokens(isolated_tokens)

    def _quarantine_tokens(self, entries):
        """重建义务已在同一事务提交；损坏凭据原字节随原文件身份改名移出待提交目录，留作恢复证据，不删除。"""
        ensure_private_dir(self.quarantine_directory)
        for name, identity in entries:
            source = self.pending_directory / name
            destination = self.quarantine_directory / name
            try:
                if _identity(source) != identity:
                    continue
                if destination.exists() or destination.is_symlink():
                    destination = self.quarantine_directory / (uuid.uuid4().hex + '.json')
                os.replace(source, destination)
            except FileNotFoundError:
                continue  # 另一修复者已隔离同一凭据。
            logging.getLogger(__name__).warning(
                'USAGE_SOURCE_INTENT_ISOLATED effect=canonical_preserved next=full_source_rebuild')

    @contextmanager
    def _pending_fd(self):
        if not nofollow_fs._supports_dir_fd():
            yield None
            return
        try:
            descriptor = nofollow_fs.open_directory_beneath(self.path.parent, (self.pending_directory.name,))
        except FileNotFoundError:
            yield None
            return
        try:
            yield descriptor
        finally:
            os.close(descriptor)

    def _unlink_committed_tokens(self, tokens, *, parent):
        for token in tokens:
            name = token + '.json'
            try:
                if parent is None:
                    unlink_file_beneath(self.pending_directory, (name,))
                    continue
                # 同一目录 FD 和来源锁贯穿校验与提交。unlinkat 只移除已登记的目录项。
                os.unlink(name, dir_fd=parent)
                os.fsync(parent)
            except FileNotFoundError:
                pass

    # LLM: query_only 与读事务都在借用处设置；S3-11a 停放复用的只读连接按 "usage_sources.read" 标签与写连接分开。
    # 函数用途: 借出来源投影的只读快照连接。
    @contextmanager
    def read_connection(self):
        pending_stamp = _stamp(self.pending_directory)
        before = self._database_identity()
        if before is None:
            raise ValueError('usage source index unavailable; coverage=unknown')

        def connect():
            return readonly_rows(connect_projection_sqlite, self.path, timeout=0.0, assign=object.__setattr__)

        with scoped_connection(self.path, True, connect, admission_wait_seconds=0.0, shared="usage_sources.read") as conn:
            conn.execute('PRAGMA query_only=ON')
            conn.execute('BEGIN')
            try:
                current = self._database_identity()
                if current is None or current[:2] != before[:2]:
                    raise ValueError('usage source index changed; coverage=unknown')
                yield conn
                # 防止 SQLite 旧快照与提交后已清空的凭据目录拼成假完整视图。
                if _stamp(self.pending_directory) != pending_stamp:
                    raise ValueError('usage source intents changed during read; coverage=unknown')
            finally:
                conn.rollback()

    @staticmethod
    def _get(conn, key, default=''):
        row = conn.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return row[0] if row else default

    @staticmethod
    def _put(conn, key, value):
        conn.execute('INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, str(value)))

    def require_complete(self, conn, generation=None):
        if self._get(conn, 'complete') != '1' or self._get(conn, 'stamp') != self.stamps():
            UsageSourcePaths.dirty(self.directory)
            raise ValueError('usage source index incomplete; coverage=unknown')
        if ((generation is not None and self._get(conn, 'generation', '0') != generation)
                or conn.execute('SELECT 1 FROM sources WHERE complete=0 LIMIT 1').fetchone() is not None
                or self._pending_one() is not None):
            raise ValueError('usage source index incomplete; coverage=unknown')

    def plan(self, *, since, until):
        with self.read_connection() as conn:
            self.require_complete(conn)
            return UsageSourcePlan(self, since, until, self._get(conn, 'generation', '0'))

    def _pending_record(self, token, *, parent=None):
        if not _valid_token(token):
            raise ValueError('usage source intent name invalid')
        name = token + '.json'
        if parent is None:
            raw = read_bytes_beneath(self.pending_directory, (name,), max_bytes=4096)
        else:
            try:
                descriptor = nofollow_fs._openat_file(parent, name, os.O_RDONLY, 0o600)
            except FileNotFoundError:
                return None
            try:
                raw = nofollow_fs._read_descriptor(descriptor, 4096)
            finally:
                os.close(descriptor)
        if raw is None:
            return None
        record = json.loads(raw)
        if type(record) is not dict or set(record) != {'thread_id'} or type(record['thread_id']) is not str:
            raise ValueError('usage source intent invalid')
        identifier = record['thread_id']
        if identifier != safe_file_stem(identifier) or identifier in {'.', '..'}:
            raise ValueError('usage source intent thread identifier is not a canonical file stem')
        if self._name_limit is None:
            # Windows also caps filesystem components at 255 characters.
            self._name_limit = os.pathconf(self.directory, 'PC_NAME_MAX') if hasattr(os, 'pathconf') else 255
        # Include the suffixes of both the append lock and the SQLite sidecars.
        if self._name_limit > 0 and any(
            len(os.fsencode(name)) > self._name_limit
            for name in (f'.{identifier}.jsonl.append-once.lock', f'.{identifier}-usage.sqlite3-journal')
        ):
            raise ValueError('usage source intent thread identifier exceeds the filesystem component limit')
        return record

    def _pending_one(self):
        try:
            with os.scandir(self.pending_directory) as entries:
                for _ in range(128):
                    entry = next(entries, None)
                    if entry is None:
                        return None
                    if entry.name.startswith('.') and entry.name.endswith('.tmp'):
                        continue  # 原子发表前的临时文件不可能已允许canonical追加。
                    token = entry.name[:-5]
                    if not entry.name.endswith('.json') or not _valid_token(token):
                        identity = self._isolation_identity(entry.name)
                        if identity is not None:
                            return {'damaged': (entry.name, identity)}
                        continue
                    identity = self._isolation_identity(entry.name)
                    try:
                        record = self._pending_record(token)
                    except (ValueError, RecursionError):
                        # 合法凭据名下的内容无法解析：仍是未结清义务，由修复者隔离并全量重建后才可完整。
                        if identity is not None:
                            return {'damaged': (entry.name, identity)}
                        continue
                    if record is not None:
                        return {'token': token, **record}
                raise ValueError('usage source pending probe incomplete')
        except FileNotFoundError:
            return None

    def _isolation_identity(self, name):
        path = self.pending_directory / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('usage source intent is not a private regular file')
        return _stat_identity(info)

    def begin(self, thread_id):
        # 独立私有intent是唯一待提交证明，不等待来源SQLite锁，也不与其它source争抢全局写锁。
        token = uuid.uuid4().hex
        write_private_json_file_atomic_unlocked(self.pending_directory / (token + '.json'), {'thread_id': thread_id})
        UsageSourcePaths.dirty(self.directory)
        return token

    def update(self, thread_id, snapshot, *, before_stamp=None, epoch=None, token=None, store=None):
        committed = []
        with self.write_connection(committed_tokens=committed) as conn:
            if token is not None:
                record = self._pending_record(token)
                if record is None:
                    return None
                if record['thread_id'] != thread_id:
                    raise ValueError('usage source intent thread_id does not match its durable record')
            result = self._install(conn, thread_id, snapshot, before_stamp=before_stamp, epoch=epoch, store=store,
                                   registered=token is not None)
            if token is not None and result is not False:
                committed.append(token)
        return result

    def apply_intents(self, intents: Sequence[UsageIntent], *, deadline: float) -> list[str]:
        """同一事务按提交顺序安装来源。提交后仍持原文件锁，收走本批已应用的凭据。"""
        if not intents:
            return []
        committed, isolated = [], []
        seen = set()
        deferred = False
        with self._pending_fd() as parent, self.write_connection(
            deadline_s=deadline, committed_tokens=committed, pending_fd=parent, isolated_tokens=isolated,
        ) as conn:
            meta = _InstallMeta(conn)
            for intent in intents:
                if intent.token in seen:
                    continue
                seen.add(intent.token)
                if not _valid_token(intent.token):
                    raise ValueError('usage source intent name invalid')
                name = intent.token + '.json'
                try:
                    record = self._pending_record(intent.token, parent=parent)
                except (ValueError, RecursionError):
                    record = {}  # 持久记录损坏，按不可信凭据隔离。
                if record is None:
                    continue  # 另一进程或恢复通道已完成该凭据。
                if record.get('thread_id') != intent.thread_id:
                    # 坏凭据不能证明它覆盖的来源：本批其余凭据照常提交，同一事务把覆盖退回全量重建，提交后再隔离原文件。
                    if (identity := self._isolation_identity(name)) is not None:
                        isolated.append((name, identity))
                    meta.scan, meta.complete = {}, False
                    continue
                snapshot = intent.store._usage_source_snapshot(intent.thread_id)
                result = self._install(conn, intent.thread_id, snapshot, before_stamp=intent.before_stamp,
                                       after_stamp=intent.after_stamp, epoch=intent.epoch, store=intent.store,
                                       registered=True, meta=meta)
                if result is not False:
                    committed.append(intent.token)
                else:
                    # 代次已变的凭据仍待修；重复或已由别处结清的凭据不应重新触发目录修复。
                    deferred = True
            if parent is not None:
                current = _stamp(self.pending_directory)
                opened = os.fstat(parent)
                if current is None or current[:2] != (opened.st_dev, opened.st_ino):
                    raise ValueError('usage source intent directory changed before commit')
            if meta.complete and meta.stamp != self.stamps():
                meta.complete = False
            meta.flush(conn)
            self._needs_prepare = (deferred or not meta.complete
                                   or conn.execute('SELECT 1 FROM sources WHERE complete=0 LIMIT 1').fetchone() is not None)
        return committed

    def _install(self, conn, thread_id, snapshot, *, before_stamp=None, after_stamp=None, epoch=None, token=None,
                 store=None, registered=None, meta=None):
        state = meta if meta is not None else _InstallMeta(conn)
        if epoch is not None and state.epoch != epoch:
            return False
        if snapshot is not None and store is not None:
            revision = tuple(store.revision(thread_id))
            if tuple(snapshot[2]) != revision:
                snapshot = (None, None, revision, False)
        if snapshot is None:
            conn.execute('DELETE FROM sources WHERE thread_id=?', (thread_id,))
        else:
            minimum, maximum, revision, complete = snapshot
            conn.execute('INSERT INTO sources VALUES(?,?,?,?,?,?) ON CONFLICT(thread_id) DO UPDATE SET '
                         'minimum=excluded.minimum,maximum=excluded.maximum,revision=excluded.revision,'
                         'complete=excluded.complete,epoch=excluded.epoch '
                         'WHERE (sources.minimum,sources.maximum,sources.revision,sources.complete,sources.epoch) '
                         'IS NOT (excluded.minimum,excluded.maximum,excluded.revision,excluded.complete,excluded.epoch)',
                         (thread_id, minimum, maximum, _text(revision), int(complete), state.epoch))
        if registered is None:
            intent = self._pending_record(token) if token is not None else None
            registered = intent is not None and intent['thread_id'] == thread_id
        scan_matches = registered and state.scan and state.scan.get('stamp') == before_stamp
        ready_matches = registered and state.complete and state.stamp == before_stamp
        current_stamp = None
        if scan_matches or ready_matches:
            # 排空异步发生：接续用写者锁内记录的写后身份，不把排空时才观察到的后续写者或锁外变化算作本次已登记变更。
            current_stamp = after_stamp if after_stamp is not None else state.observe_stamp(self, before_stamp)
            if after_stamp is None and current_stamp != before_stamp:
                scan_matches = ready_matches = False
        if scan_matches:
            # 只承认同一pending写者的已登记变更；新源已带当前epoch，不因忙owner反复回到目录前缀。
            state.scan['stamp'] = current_stamp
        if ready_matches:
            state.stamp = current_stamp
        else:
            state.complete = False
        state.generation += 1
        if meta is None:
            state.flush(conn)

    def _prune_unpublished_temps(self, limit):
        examined, deleted = 0, 0
        _stamp(self.pending_directory)
        try:
            with os.scandir(self.pending_directory) as entries:
                for _ in range(limit):
                    entry = next(entries, None)
                    if entry is None:
                        break
                    examined += 1
                    parts = entry.name.split('.')
                    own_temp = (len(parts) == 5 and parts[0] == '' and parts[2] == 'json' and parts[4] == 'tmp'
                                and all(len(parts[index]) == 32 and all(ch in '0123456789abcdef' for ch in parts[index])
                                        for index in (1, 3)))
                    if own_temp and entry.stat(follow_symlinks=False).st_mtime <= time.time() - 300:
                        unlink_file_beneath(self.pending_directory, (entry.name,))
                        deleted += 1
        except FileNotFoundError:
            pass
        return examined, deleted

    def prepare(self, store, *, limit=16, deadline=None):
        if type(limit) is not int or not 1 <= limit <= 128:
            raise ValueError('usage source prepare limit must be 1..128')
        try:
            if deadline is not None and time.monotonic() >= deadline:
                return {'coverage': 'partial', 'sources_examined': 0, 'cursor': {'budget_exhausted': True}, 'errors': []}
            examined, deleted = self._prune_unpublished_temps(limit)
            if deleted:
                return {'coverage': 'partial', 'sources_examined': examined, 'cursor': {'unpublished_temps': True}, 'errors': []}
            return self._prepare(store, limit=limit, deadline=deadline)
        except BlockingIOError:
            return {'coverage': 'partial', 'sources_examined': 0, 'cursor': {'busy': True}, 'errors': []}
        except sqlite3.Error as error:
            code = getattr(error, 'sqlite_errorcode', 0) & 255
            if code in (5, 6):
                return {'coverage': 'partial', 'sources_examined': 0, 'cursor': {'busy': True}, 'errors': []}
            return {'coverage': 'unknown', 'sources_examined': 0, 'cursor': {'retry': True},
                    'errors': [{'code': 'USAGE_SOURCE_INDEX_UNREADABLE'}]}
        except (OSError, ValueError, RuntimeError):
            return {'coverage': 'unknown', 'sources_examined': 0, 'cursor': {'retry': True},
                    'errors': [{'code': 'USAGE_SOURCE_INDEX_UNREADABLE'}]}

    def _prepare(self, store, *, limit=16, deadline=None):
        """最多limit个目录/源步骤；目录cookie持久化在本索引meta，重启不重扫前缀。"""
        from ..user_space.directory_paging import directory_page

        if type(limit) is not int or not 1 <= limit <= 128:
            raise ValueError('usage source prepare limit must be 1..128')
        if deadline is not None and time.monotonic() >= deadline:
            return {'coverage': 'partial', 'sources_examined': 0, 'cursor': {'budget_exhausted': True}, 'errors': []}
        isolated = []
        with self.write_connection(isolated_tokens=isolated) as conn:
            complete = self._get(conn, 'complete') == '1' and self._get(conn, 'stamp') == self.stamps()
            writing = self._pending_one()
            if writing is not None and writing.get('damaged'):
                # 坏凭据不知覆盖哪个来源：先在本事务把覆盖退回一次新的全量清点，提交后再隔离原文件，
                # 中途退出只会重复隔离；完整性只能由隔离之后开始的清点重新签发。
                self._put(conn, 'scan', '{}')
                self._put(conn, 'complete', 0)
                isolated.append(writing['damaged'])
                return {'coverage': 'partial', 'sources_examined': 1, 'cursor': {'isolated_intent': True}, 'errors': []}
            after = self._get(conn, 'repair_after')
            pending = conn.execute('SELECT thread_id FROM sources WHERE complete=0 AND thread_id>? ORDER BY thread_id LIMIT 1',
                                   (after,)).fetchone()
            if pending is None:
                pending = conn.execute('SELECT thread_id FROM sources WHERE complete=0 ORDER BY thread_id LIMIT 1').fetchone()
            if complete and pending is None and writing is None:
                return {'coverage': 'complete', 'sources_examined': 0, 'cursor': None, 'errors': []}
            if pending is not None:
                self._put(conn, 'repair_after', pending[0])
        if writing is not None or (complete and pending is not None):
            identifier = writing['thread_id'] if writing is not None else pending[0]
            token = writing['token'] if writing is not None else None
            try:
                store._reconcile_usage_source(identifier, token=token)
                return {'coverage': 'partial', 'sources_examined': 1, 'cursor': {'pending_source': identifier}, 'errors': []}
            except BlockingIOError:
                return {'coverage': 'partial', 'sources_examined': 1, 'cursor': {'busy': True}, 'errors': []}
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                return {'coverage': 'unknown', 'sources_examined': 1, 'cursor': {'pending_source': identifier},
                        'errors': [{'code': 'USAGE_SOURCE_UNREADABLE', 'thread_id': identifier}]}
        work, errors = 0, []
        with self.write_connection() as conn:
            state = json.loads(self._get(conn, 'scan', '{}'))
            if not state:
                epoch = int(self._get(conn, 'epoch', '0')) + 1
                state = {'phase': 0, 'epoch': epoch, 'stamp': self.stamps(), 'cursor': {}}
                self._put(conn, 'epoch', epoch)
                self._put(conn, 'complete', 0)
            # 每片至少走一步：慢盘上光开库就可能用完本片，只看时钟会每片都停在原处。
            while work < limit and (not work or deadline is None or time.monotonic() < deadline):
                if state['phase'] == 2:
                    if state['stamp'] != self.stamps():
                        state = {}
                        break
                    stale = conn.execute('SELECT thread_id FROM sources WHERE epoch<? ORDER BY epoch,thread_id LIMIT ?',
                                         (state['epoch'], limit - work)).fetchall()
                    for row in stale:
                        conn.execute('DELETE FROM sources WHERE thread_id=? AND epoch<?', (row[0], state['epoch']))
                    work += max(1, len(stale))
                    if not stale:
                        self._put(conn, 'stamp', self.stamps())
                        self._put(conn, 'complete', 1)
                        self._put(conn, 'generation', int(self._get(conn, 'generation', '0')) + 1)
                        state = {}
                        break
                    continue
                parts = (self.directory.name,) if state['phase'] == 0 else (self.directory.name, 'archive')
                names, cookie, finished = directory_page(self.directory.parent, parts, state['cursor'], limit - work)
                work += max(1, cookie.pop('last_scanned', len(names)))
                state['cursor'] = cookie
                for name in names:
                    identifier = Path(name).stem if state['phase'] == 0 and name.endswith('.jsonl') else (
                        name if state['phase'] == 1 else None)
                    if identifier is None:
                        continue
                    try:
                        snapshot = store._usage_source_snapshot(identifier, prepare=False)
                        self._install(conn, identifier, snapshot, epoch=state['epoch'], store=store)
                    except (OSError, ValueError, RuntimeError, sqlite3.Error):
                        self._install(conn, identifier, (None, None, (), False), epoch=state['epoch'])
                        errors.append({'code': 'USAGE_SOURCE_UNREADABLE', 'thread_id': identifier})
                if finished:
                    state['phase'] += 1
                    state['cursor'] = {}
                    if state['phase'] == 2 and state['stamp'] != self.stamps():
                        state = {}
                        break
            self._put(conn, 'scan', _text(state))
            ready = (not state and self._get(conn, 'complete') == '1' and self._get(conn, 'stamp') == self.stamps()
                     and conn.execute('SELECT 1 FROM sources WHERE complete=0 LIMIT 1').fetchone() is None
                     and self._pending_one() is None)
        return {'coverage': 'complete' if ready else 'unknown' if errors else 'partial', 'sources_examined': work,
                'cursor': None if ready else {'phase': state.get('phase', 0), 'epoch': state.get('epoch', 0)}, 'errors': errors}
