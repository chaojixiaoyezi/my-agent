"""临时磁盘投影保留分片续点；只有稳定且完整的 canonical 核对才能证明空闲。"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import sqlite3
import stat
import tempfile
import threading
import time

from ..common.nofollow_fs import _portable_directory, _supports_dir_fd, open_directory_beneath
from ..io.bounded_directory import DirectoryCursor
from ..user_space import kept_files
from ..user_space.directory_paging import directory_page
from .store_claims import _read_claim_report

_LOCK = threading.RLock()
_CACHE = None
_EXITING_PID = None
_PORTABLE = {}
_NATIVE = os.name != "nt"


def _signature(path):
    tok = kept_files.change_token(path)
    if tok is not None:
        return ("kept", int(tok))
    try:
        stat = path.stat()
        return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns
    except FileNotFoundError:
        return None


def _small_proof(directory):
    """最多17项区分小目录，工作量由条数封顶；原子换叶的 inode 使同时间刻度的变更也可见。"""
    tok = kept_files.change_token(directory)
    if tok is not None:
        names = kept_files.listing(directory, "*.json", page_size=32)
        if len(names) > 16:
            return None, 17, None
        return hashlib.sha256(json.dumps([tok, list(names)]).encode()).hexdigest(), len(names), names
    descriptor = None
    try:
        try:
            info = directory.lstat()
        except FileNotFoundError:
            return hashlib.sha256(b'[]').hexdigest(), 0, ()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError('claim_directory_not_real')
        strict = (_supports_dir_fd() and getattr(os, 'O_NOFOLLOW', 0) and getattr(os, 'O_DIRECTORY', 0))
        if strict:
            descriptor = open_directory_beneath(directory.parent, (directory.name,), require_dir_fd=True)
        else:
            _portable_directory(directory.parent, (directory.name,), create=False)
        rows, bounded = [], []
        with os.scandir(directory if descriptor is None else descriptor) as entries:
            for entry in entries:
                if len(bounded) == 16:
                    return None, 17, None
                bounded.append(entry)
            # 先确认确为小目录再stat；大历史目录不做每拍两组无用的16次元数据IO。
            for entry in bounded:
                info = entry.stat(follow_symlinks=False)
                rows.append((entry.name, info.st_dev, info.st_ino, info.st_size,
                             info.st_mtime_ns, info.st_ctime_ns, info.st_mode))
        return hashlib.sha256(json.dumps(sorted(rows)).encode()).hexdigest(), len(rows), tuple(row[0] for row in rows)
    finally:
        if descriptor is not None:
            os.close(descriptor)


def close_claim_activity_projection():
    """同一模块锁内先归还流和连接，再删本进程目录；可重复关闭并重建下一代。"""
    global _CACHE
    with _LOCK:
        error = None
        for key, (stream, _accessed) in list(_PORTABLE.items()):
            try:
                stream.close()
            except BaseException as exc:
                if error is None:
                    error = exc
            else:
                _PORTABLE.pop(key, None)
        cached = _CACHE
        if cached is not None:
            pid, directory, conn = cached[:3]
            # 关闭失败不得让下次读者借到半初始化或已关闭的连接。
            _CACHE = pid, directory, conn, False
            if pid != os.getpid():
                directory._finalizer.detach()
            try:
                if conn is not None:
                    conn.close()
                _CACHE = pid, directory, None, False
                if pid == os.getpid():
                    directory.cleanup()
                _CACHE = None
            except BaseException as exc:
                if error is None:
                    error = exc
        if error is not None:
            raise error


def _close_at_exit():
    global _EXITING_PID
    with _LOCK:
        # 更早注册的退出回调还可能查询；只能返回unknown，不能在已清理后重建目录。
        _EXITING_PID = os.getpid()
        close_claim_activity_projection()


# 不逐代捕获连接；TD自动finalizer由本模块接管，退出必须按同一关闭顺序。
atexit.register(_close_at_exit)


def _before_fork():
    # 动态读取当前锁：child 重置后再次 fork 也必须守住自己的 SQL/目录流边界。
    _LOCK.acquire()


def _after_fork_parent():
    _LOCK.release()


def _after_fork():
    global _LOCK
    _LOCK = threading.RLock()
    # 继承的PID不匹配：只关本子进程副本，绝不cleanup父进程目录。
    close_claim_activity_projection()


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(before=_before_fork, after_in_parent=_after_fork_parent,
                        after_in_child=_after_fork)


def _connection():
    global _CACHE
    if os.getpid() == _EXITING_PID:
        raise sqlite3.OperationalError('claim projection process exit in progress')
    if (_CACHE is not None and (_CACHE[0] != os.getpid() or not _CACHE[3])) or (_CACHE is None and _PORTABLE):
        close_claim_activity_projection()
    if _CACHE is None:
        # 一个进程只持有一个缓存连接；未ready资源也登记，异常不能交给GC碰运气。
        directory = tempfile.TemporaryDirectory(prefix='my-agent-claim-view-')
        _CACHE = os.getpid(), directory, None, False
        conn = None
        try:
            # weakref退出清理不能早于仍由_CACHE持有的SQLite句柄。
            directory._finalizer.detach()
            conn = sqlite3.connect(os.path.join(directory.name, 'projection.sqlite3'),
                                   check_same_thread=False, timeout=0)
            _CACHE = os.getpid(), directory, conn, False
            conn.execute('PRAGMA journal_mode=MEMORY')
            conn.execute('PRAGMA synchronous=OFF')
            conn.execute('PRAGMA cache_size=-256')
            conn.execute('PRAGMA mmap_size=0')
            conn.executescript('''
                CREATE TABLE scans (store TEXT PRIMARY KEY, signature TEXT, generation INTEGER,
                    cursor TEXT, complete INTEGER, unknown INTEGER, checked REAL, last_access REAL);
                CREATE INDEX scan_access ON scans(last_access);
                CREATE INDEX scan_waiting ON scans(complete,generation);
                CREATE TABLE busy (store TEXT, generation INTEGER, thread TEXT,
                    PRIMARY KEY(store,generation,thread));
                CREATE TABLE retired (store TEXT, generation INTEGER, PRIMARY KEY(store,generation));
            ''')
            _CACHE = os.getpid(), directory, conn, True
        except BaseException as primary:
            if conn is not None:
                _CACHE = os.getpid(), directory, conn, False
            try:
                close_claim_activity_projection()
            except BaseException as cleanup_error:
                primary.add_note('claim projection cleanup failed: ' + type(cleanup_error).__name__)
            raise
    return _CACHE[2]


def _consume_claim(conn, key, generation, directory, name):
    if not name.endswith('.json'):
        return False
    path = directory / name
    if kept_files.active_ref(path) is not None:
        if not kept_files.exists(path):
            return True
    elif path.is_symlink() or not path.is_file():
        return True
    claim, error = _read_claim_report(path)
    if error or claim.get('status') not in {'running', 'claimed', 'finished', 'failed', 'cancelled'}:
        return True
    if claim['status'] in {'running', 'claimed'}:
        identity = claim.get('thread_id')
        if not isinstance(identity, str) or not identity:
            return True
        conn.execute('INSERT OR IGNORE INTO busy VALUES (?,?,?)', (key, generation, identity))
    return False


def _advance_portable_resident(conn):
    # 只借已由原入口校验并持有的目录流，不替当前请求发现或打开其它owner根。
    # 当前调用仍只收到自己的结果；所有帮助工作共享本拍条目/时间预算，不写canonical。
    if not _PORTABLE:
        return
    keys = tuple(_PORTABLE)
    row = conn.execute('SELECT store,signature,generation,unknown FROM scans WHERE complete=0 AND store IN ('
                       + ','.join('?' for _ in keys) + ') ORDER BY generation LIMIT 1', keys).fetchone()
    if row is None:
        return
    key, signature, generation, unknown = row
    stream, _accessed = _PORTABLE[key]
    from pathlib import Path
    directory = Path(key)
    expected = json.loads(signature)
    def retire():
        stream.close()
        _PORTABLE.pop(key, None)
        conn.execute('INSERT OR IGNORE INTO retired VALUES (?,?)', (key, generation))
        conn.execute('DELETE FROM scans WHERE store=?', (key,))
    def same_directory():
        try:
            real = stat.S_ISDIR(directory.lstat().st_mode)
        except FileNotFoundError:
            return False
        return real and json.dumps(_signature(directory)) == signature
    if (stream.identity is None or expected is None or tuple(expected[:2]) != stream.identity
            or not same_directory()):
        retire()
        return
    complete = False
    try:
        # 不能调用会在换代时重新open的next_entry；只消费本来持有的同一目录流。
        entry = next(stream.entries)
    except StopIteration:
        complete = True
    if not same_directory():
        retire()
        return
    if not complete:
        unknown = _consume_claim(conn, key, generation, directory, entry.name) or bool(unknown)
    if not same_directory():
        retire()
        return
    if complete:
        stream.close()
        _PORTABLE.pop(key, None)
    else:
        _PORTABLE[key] = stream, time.monotonic()
    conn.execute('UPDATE scans SET complete=?,unknown=?,checked=? WHERE store=? AND generation=?',
                 (int(complete), int(unknown), time.monotonic() if complete else 0, key, generation))


def _page(conn, key, directory, cursor):
    if kept_files.active_dir(directory) is not None:
        after = str(cursor.get("_kept_after") or "")
        remaining = [name for name in kept_files.listing(directory, "*.json") if name > after]
        if not remaining:
            return [], {}, True
        picked = remaining[0]
        next_cursor = dict(cursor)
        next_cursor["_kept_after"] = picked
        return [picked], next_cursor, len(remaining) == 1
    if _NATIVE:
        return directory_page(directory.parent, (directory.name,), cursor, 1)
    # Windows 没有可恢复的 dir_fd cookie：固定槽只接纳队首，不淘汰进行中的流。
    for stored, (stream, accessed) in list(_PORTABLE.items()):
        if stored != key and time.monotonic() - accessed > 60:
            stream.close()
            del _PORTABLE[stored]
            conn.execute('INSERT OR IGNORE INTO retired SELECT store,generation FROM scans WHERE store=?', (stored,))
            conn.execute('DELETE FROM scans WHERE store=?', (stored,))
    if key not in _PORTABLE:
        oldest = conn.execute('SELECT store FROM scans WHERE complete=0 '
                              'ORDER BY generation LIMIT 1').fetchone()
        if len(_PORTABLE) >= 8 or (_PORTABLE and oldest and oldest[0] != key and oldest[0] not in _PORTABLE):
            _advance_portable_resident(conn)
            return [], cursor, False
        _PORTABLE[key] = DirectoryCursor(), time.monotonic()
    stream, _ = _PORTABLE[key]
    _PORTABLE[key] = stream, time.monotonic()
    entry = stream.next_entry(directory)
    if entry is None:
        del _PORTABLE[key]
        return [], {}, True
    return [entry.name], {}, False


def _cleanup(conn):
    # 只过期长期未访问的 store；数量压力不会丢失活跃扫描续点。
    for key, generation in conn.execute('SELECT store,generation FROM scans '
                                       'WHERE last_access<? ORDER BY last_access LIMIT 4',
                                       (time.monotonic() - 3600,)).fetchall():
        conn.execute('INSERT OR IGNORE INTO retired VALUES (?,?)', (key, generation))
        conn.execute('DELETE FROM scans WHERE store=?', (key,))
    retired = conn.execute('SELECT store,generation FROM retired LIMIT 1').fetchone()
    if retired is None:
        return
    conn.execute('DELETE FROM busy WHERE rowid IN (SELECT rowid FROM busy '
                 'WHERE store=? AND generation=? LIMIT 128)', retired)
    if conn.execute('SELECT 1 FROM busy WHERE store=? AND generation=? LIMIT 1', retired).fetchone() is None:
        conn.execute('DELETE FROM retired WHERE store=? AND generation=?', retired)


def claim_activity_state(storage, thread_id, unfinished='activity_unknown'):
    """每拍最多128项；超过16项的目录另受25ms片限，跨 store 淘汰、线程切换不丢失目录续点。

    unfinished 是本片没核完、也没看到本会话活动时的答案。开始前没证明空闲就不开始；已付过摘要费的压缩
    传空串继续做，后面的检查从续点往下核。坏记录和读取失败不算没核完，始终是 activity_unknown。
    目录 cookie 与活跃线程只存在进程私有临时 SQLite 中，不授予 claim 状态。
    canonical 原子换叶使目录版本变化，旧代投影立即失效、垃圾分片回收。
    """
    directory = storage.background_claims_dir
    try:
        with _LOCK:
            conn = _connection()
            try:
                with conn:
                    _cleanup(conn)
                    deadline = time.monotonic() + .025
                    proof, probe_items, small_names = _small_proof(directory)
                    signature = json.dumps(_signature(directory))
                    key = str(directory.absolute())
                    row = conn.execute('SELECT signature,generation,cursor,complete,unknown,checked '
                                       'FROM scans WHERE store=?', (key,)).fetchone()
                    if row is None:
                        generation, cursor, complete, unknown, checked = time.monotonic_ns(), {}, False, False, 0
                    elif (row[0] != signature or json.loads(row[2]).get('_small_proof') != proof
                          or row[3] and time.monotonic() - row[5] >= 5
                          or json.loads(row[2]).get('_awaiting_proof') and time.monotonic() - json.loads(row[2]).get('_source_checked', 0) >= 5
                          or key in _PORTABLE and time.monotonic() - _PORTABLE[key][1] > 60):
                        conn.execute('INSERT OR IGNORE INTO retired VALUES (?,?)', (key, row[1]))
                        portable = _PORTABLE.pop(key, None)
                        if portable:
                            portable[0].close()
                        generation, cursor, complete, unknown, checked = time.monotonic_ns(), {}, False, False, 0
                    else:
                        _, generation, encoded, complete, unknown, checked = row
                        cursor = json.loads(encoded)
                    conn.execute('INSERT OR REPLACE INTO scans VALUES (?,?,?,?,?,?,?,?)',
                                 (key, signature, generation, json.dumps(cursor), int(complete), int(unknown), checked, time.monotonic()))
                    complete = bool(complete or cursor.get('_awaiting_proof'))
                    if not complete and small_names is not None:
                        # 小目录proof已有完整且有界的名字集，不应等待无关大目录的八个FD槽。
                        # 至多16项由条数封顶，一次读完；按时间中断只会让慢机器反复重来，始终没有结论。
                        for name in small_names:
                            unknown = _consume_claim(conn, key, generation, directory, name) or unknown
                        complete, checked = True, time.monotonic()
                    elif not complete:
                        # 单项推进保证 canonical 读取也受时间预算约束；cookie 立即落入本事务。
                        # 为前后小目录探针各预留至多17项，总目录项成本仍不超过128。
                        for _ in range(128 - probe_items - 17):
                            names, cursor, complete = _page(conn, key, directory, cursor)
                            for name in names:
                                unknown = _consume_claim(conn, key, generation, directory, name) or unknown
                            if complete or time.monotonic() >= deadline:
                                break
                        if complete:
                            checked = time.monotonic()
                    if complete and not checked:
                        checked = cursor.get('_source_checked', 0) or time.monotonic()
                    if complete:
                        cursor['_source_checked'] = checked
                    cursor['_awaiting_proof'] = bool(complete)
                    cursor['_small_proof'] = proof
                    conn.execute('INSERT OR REPLACE INTO scans VALUES (?,?,?,?,?,?,?,?)',
                                 (key, signature, generation, json.dumps(cursor), int(complete), int(unknown), checked, time.monotonic()))
                    if conn.execute('SELECT 1 FROM busy WHERE store=? AND generation=? AND thread=?',
                                    (key, generation, thread_id)).fetchone():
                        return 'foreground_active'
                    if unknown:
                        return 'activity_unknown'
                    if small_names is None and time.monotonic() >= deadline:
                        # 正常预算yield必须提交本片续点/busy证明；回滚SQL时Windows目录流已经前移，
                        # 随后可能漏掉这一片的活动claim。
                        conn.execute('UPDATE scans SET complete=0,checked=0 WHERE store=?', (key,))
                        return unfinished
                    after_proof, _, _ = _small_proof(directory)
                    if not complete or after_proof != proof or json.dumps(_signature(directory)) != signature:
                        return unfinished
                    return ''
            except (OSError, ValueError, TypeError, sqlite3.Error):
                # 回滚和便携流复位守同一模块锁，其他线程不能看到丢失busy证明的前移流。
                for stream, _accessed in _PORTABLE.values():
                    try:
                        stream.close()
                    except OSError:
                        pass  # 原故障仍返回unknown；一把流关闭失败不能跳过其它FD。
                _PORTABLE.clear()
                raise
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return 'activity_unknown'
