# LLM: 只是可丢弃、可重建的派生加速：热转写本旁的点文件 `.<thread>.jsonl.positions.v1`，逐记录封印并绑定 dev/ino；
#   读方必须先用一次完整前缀 SHA-256 与末记录摘要比对通过（内容级验证，不只信元数据）才采用，否则走原冷解析并重写。
#   旧版本不认识此文件，回滚/再升级照常；只追加，不改写规范转写本。解析语义（行身份、display判定）变化必须升 schema。
# 模块用途: 持久化消息位置索引（行偏移/长度/逐行SHA-256/消息ID/display），使冷进程不再逐行解析整份巨大热转写本。
from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import threading
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

POSITIONS_SCHEMA = 'conversation_transcript_positions.v1'
_RECORD_KEYS = frozenset({'schema', 'identity', 'thread_id', 'start', 'through', 'lines', 'digest', 'rows', 'seal'})
# 同进程内“核对点文件长度→追加一条记录”串行化，避免两个读方并发续写同一段；跨进程并发由起点/封印校验兜底（坏段即停、下次整份重写）。
_APPEND_LOCK = threading.Lock()


# 类用途: 一份通过结构与封印校验的持久位置索引（尚未做内容级前缀验证）。
@dataclass(frozen=True, slots=True)
class PersistedPositions:
    rows: tuple[tuple[int, int, bytes, str, bool], ...]
    through: int
    lines: int
    digest: bytes
    thread_id: str
    size: int
    clean: bool


# 函数用途: 返回热转写本对应的位置索引点文件名（与 append-once/rotation stage 同目录同命名习惯）。
def positions_name(path: Path) -> str:
    return f'.{path.name}.positions.v1'


def resolve_transcript_owner_dedupe(path: Path) -> tuple[Path, str] | None:
    """用 extract_user_owner_root 纯路径分量解析 owner 根与会话相对键，不触碰磁盘。"""
    from ..user_space.kept_file_families import _valid_wildcard_value, extract_user_owner_root

    split = extract_user_owner_root(path.parts)
    if split is None:
        return None
    owner_root, remainder = split
    if (
        len(remainder) == 3
        and remainder[:2] == ("conversations", "messages")
        and remainder[2].endswith(".jsonl")
        and not remainder[2].startswith(".")
    ):
        return owner_root, "/".join(remainder)
    if (
        len(remainder) == 7
        and remainder[:3] == ("workspace", "runtime", "workspaces")
        and _valid_wildcard_value(remainder[3])
        and remainder[4:6] == ("conversations", "messages")
        and remainder[6].endswith(".jsonl")
        and not remainder[6].startswith(".")
    ):
        return owner_root, "/".join(remainder)
    return None


def legacy_dedupe_sqlite_paths(path: Path) -> tuple[Path, ...]:
    from ..path_access_policy import SQLITE_SIDECAR_SUFFIXES

    database = path.with_name(f'.{path.name}.dedupe.sqlite3')
    return (database, *(database.with_name(database.name + suffix) for suffix in SQLITE_SIDECAR_SUFFIXES))


def dedupe_uses_runtime_db(path: Path) -> bool:
    resolved = resolve_transcript_owner_dedupe(path)
    if resolved is None:
        return False
    from ..user_space import kept_files
    from .message_scan import is_owner_message_dedupe_marked

    if kept_files.is_writable_process():
        return True
    return is_owner_message_dedupe_marked(resolved[0])


def transcript_derived_paths(path: Path) -> tuple[Path, ...]:
    positions = path.with_name(positions_name(path))
    if dedupe_uses_runtime_db(path):
        return (positions,)
    return (positions, *legacy_dedupe_sqlite_paths(path))


def transcript_derived_hot(path: Path) -> Path | None:
    if not path.name.startswith('.'):
        return None
    head, sep, _suffix = path.name.rpartition('.jsonl.')
    if not sep or len(head) <= 1:
        return None
    hot = path.with_name(head[1:] + '.jsonl')
    all_candidates = (hot.with_name(positions_name(hot)), *legacy_dedupe_sqlite_paths(hot))
    return hot if path in all_candidates else None


def transcript_derived_stamp(path: Path) -> os.stat_result | None:
    """文件身份只用元数据。尤其不能打开 SQLite 文件作普通文件指纹读取。"""
    try:
        observed = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(observed.st_mode) or observed.st_nlink != 1:
        raise OSError(f"转录派生成员必须为普通单链接文件: {path.name}")
    return observed


@contextmanager
def quiesce_transcript_derived(hot_path: Path, related_hot: Path | None = None):
    """持规范消息锁调用。原 SQLite 锁守住搬移、撤回和删除，所有托管连接已关闭。"""
    from ..io.sqlite_probe import require_plain_sqlite_files, sqlite_connections_locked_out

    hot_paths = (hot_path,) if related_hot is None else (hot_path, related_hot)
    with ExitStack() as locks:
        for hot in hot_paths:
            if dedupe_uses_runtime_db(hot):
                continue
            members = legacy_dedupe_sqlite_paths(hot)
            for member in members:
                transcript_derived_stamp(member)
            database = members[0]
            if transcript_derived_stamp(database) is not None:
                require_plain_sqlite_files(database, beneath=hot.parent)
                # Windows 原生 rename/unlink 拒绝未共享删除的外部句柄；不可自己另开一个阻止搬移的句柄。
                if os.name != "nt":
                    locks.enter_context(sqlite_connections_locked_out(database))
        yield


# 函数用途: 计算一条记录正文（不含封印）的规范SHA-256封印。
def _seal(body) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


# LLM: 行必须首尾相接覆盖[start, through)，无空行/坏行（lines按行数累加）；任何字段异常返回None，调用方停在该记录。
# 函数用途: 校验一条原始记录并返回其行元组，绑定身份、线程与前一条记录的边界。
def _valid_record(line: bytes, identity, start: int, lines: int, thread_id):
    if not line.endswith(b'\n'):
        return None
    try:
        record = json.loads(line)
    except (ValueError, UnicodeError):
        return None
    if (type(record) is not dict or set(record) != _RECORD_KEYS or record['schema'] != POSITIONS_SCHEMA
            or record['identity'] != list(identity) or record['start'] != start
            or type(record['thread_id']) is not str or not record['thread_id']
            or (thread_id is not None and record['thread_id'] != thread_id)
            or type(record['through']) is not int or type(record['lines']) is not int
            or type(record['rows']) is not list or record['lines'] != lines + len(record['rows'])
            or type(record['digest']) is not str or len(record['digest']) != 64
            or record['seal'] != _seal({key: value for key, value in record.items() if key != 'seal'})):
        return None
    rows, end = [], start
    for row in record['rows']:
        if (type(row) is not list or len(row) != 5 or row[0] != end or type(row[1]) is not int or row[1] <= 0
                or type(row[2]) is not str or len(row[2]) != 64 or type(row[3]) is not str or not row[3]
                or type(row[4]) is not bool):
            return None
        try:
            digest = bytes.fromhex(row[2])
        except ValueError:
            return None
        rows.append((end, row[1], digest, row[3], row[4]))
        end += row[1]
    if end != record['through']:
        return None
    try:
        return record, rows, bytes.fromhex(record['digest'])
    except ValueError:
        return None


# LLM: 读取上限复用转写本单段上限；从头逐条校验，遇首条坏/残记录即停（clean=False 让下次写方整份重写）。
#   只做结构与封印校验，不读热文件；内容级前缀验证由调用方以完整SHA-256完成。
# 函数用途: 读取并校验热转写本的持久位置索引，返回可用前缀或None。
def load_positions(path: Path, identity, through: int) -> PersistedPositions | None:
    from ..common.nofollow_fs import read_bytes_beneath
    from .message_scan import TRANSCRIPT_MAX_SEGMENT_BYTES

    try:
        raw = read_bytes_beneath(path.parent, (positions_name(path),), max_bytes=TRANSCRIPT_MAX_SEGMENT_BYTES)
    except (OSError, ValueError):
        return None
    if raw is None:
        return None
    rows, end, lines, digest, thread_id, consumed = [], 0, 0, None, None, 0
    for line in raw.splitlines(keepends=True):
        valid = _valid_record(line, identity, end, lines, thread_id)
        if valid is None:
            break
        record, record_rows, digest = valid
        rows.extend(record_rows)
        end, lines, thread_id = record['through'], record['lines'], record['thread_id']
        consumed += len(line)
    if digest is None or end > through:
        return None
    return PersistedPositions(tuple(rows), end, lines, digest, thread_id, consumed, consumed == len(raw))


# 函数用途: 把一段行元组编码为一条带封印的记录行。
def _record(identity, thread_id, start, rows, through, lines, digest_hex) -> bytes:
    body = {'schema': POSITIONS_SCHEMA, 'identity': list(identity), 'thread_id': thread_id, 'start': start,
            'through': through, 'lines': lines, 'digest': digest_hex,
            'rows': [[offset, length, digest.hex(), message_id, display]
                     for offset, length, digest, message_id, display in rows]}
    body['seal'] = _seal(body)
    return (json.dumps(body, sort_keys=True, separators=(',', ':')) + '\n').encode()


# LLM: 有可续接的干净持久状态时只追加新行一条记录（O(新行)），且追加前核对点文件长度仍等于本进程所知；
#   否则原子整份重写（首次缺失/损坏/他方改动后各一次）。失败只记日志返回None，下次整份重写；绝不影响本次读取结果。
# 函数用途: 把内存位置索引的新增部分写入持久位置索引，返回新的持久状态(点文件字节数, 覆盖边界, 行数)。
def persist_positions(path: Path, identity, thread_id: str, rows, through: int, lines: int, digest_hex: str,
                      persisted, source_signature, *, message_locked=False):
    from ..common.cache_freshness import cache_stat_signature
    from ..common.nofollow_fs import write_bytes_atomic_beneath
    from .message_scan import locked_transcript_path

    name = positions_name(path)
    try:
        append = persisted is not None and persisted[0] is not None
        start = persisted[1] if append else 0
        data = _record(identity, thread_id, start, rows, through, lines, digest_hex)
        with (nullcontext() if message_locked else locked_transcript_path(path, blocking=False)):
            observed = transcript_derived_stamp(path)
            if observed is None or cache_stat_signature(observed) != source_signature or observed.st_size < through:
                return None
            if append:
                size = persisted[0]
                with _APPEND_LOCK:
                    descriptor = os.open(path.parent / name, os.O_WRONLY | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0))
                    try:
                        target = os.fstat(descriptor)
                        if not stat.S_ISREG(target.st_mode) or target.st_nlink != 1 or target.st_size != size:
                            return None
                        view = memoryview(data)
                        while view:
                            view = view[os.write(descriptor, view):]
                    finally:
                        os.close(descriptor)
                return size + len(data), through, lines
            write_bytes_atomic_beneath(path.parent, (name,), data)
            return len(data), through, lines
    except (OSError, ValueError, TypeError) as exc:
        logger.warning('TRANSCRIPT_POSITIONS_SKIPPED path=%s error_type=%s', path.name, type(exc).__name__)
        return None
