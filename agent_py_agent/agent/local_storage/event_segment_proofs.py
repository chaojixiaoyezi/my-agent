from __future__ import annotations

# LLM: S2-1（裁决 1）：每个封存段的删除都要有独立证明，`break` 只作"后面的段多半也还活着"的扫描优化。
#   按龄：段名日期（留一天余量）与段尾 created_at 都早于保留期，不依赖 SQL。
#   按量：轮转时的 manifest 记下的 DB 身份与当前库一致，且逐行读完整段、段内全部 event_id 都已不在表中。
#   读不出或损坏的段移入隔离目录并留记录，不阻塞其后的段；隔离段只按龄删除。活动文件从不打开、截断或替换。
# 模块用途: 提供封存事件段的按龄判定、manifest 读取、按量续读证明与坏段隔离。
import json
import os
import re
import stat
import time
from contextlib import contextmanager
from datetime import date, timedelta
from functools import partial
from pathlib import Path

from ..common.json_io import _sync_parent_directory, write_private_json_file_atomic_unlocked
from ..common.nofollow_fs import ensure_private_dir, open_directory_beneath, unlink_file_beneath
from ..memory_archive._storage_dates import _coerce_datetime, _date_key
from ..user_space.storage_lanes import (
    STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT,
    STORAGE_LANE_SLICE_BYTES,
    STORAGE_LANE_SLICE_ENTRIES,
)
from .events import EVENT_SEGMENT_MANIFEST_SCHEMA, event_segment_manifest_path

# metadata 里按量证明续读游标的键；只记录当前正在核对的那一个段。
EVENT_SEGMENT_VERIFY_KEY = "events_segment_verify"
# 封存段目录下的隔离子目录名；坏段移进来后只按龄删除。
EVENT_SEGMENT_QUARANTINE_DIRNAME = "quarantine"
# manifest 与隔离记录都很小；超过此字节数按坏 manifest 处理，不读入内存。
EVENT_SEGMENT_MANIFEST_MAX_BYTES = 64 * 1024
# 段尾窗口字节数，与轮转判定封存日期时读取的尾窗一致。
EVENT_SEGMENT_TAIL_WINDOW_BYTES = 64 * 1024
# 一条 IN 查询的参数个数，兼容 SQLite 默认变量上限（与现有前缀删除批次一致）。
EVENT_SEGMENT_SQL_BATCH_COUNT = 900
# 轮转只产生 "<UTC 日期>[.<序号>].jsonl"；其他名字不是本维护封存的，不碰也不阻塞。
_SEGMENT_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})(?:\.\d+)?\.jsonl")


class EventSegmentCorrupt(ValueError):
    """段内容无法证明（坏行、缺换行、超长行）；调用方隔离该段。"""


# 函数用途: 从轮转产生的段名取 UTC 日期；不是本维护封存的名字返回 None。
def segment_day(name: str) -> date | None:
    match = _SEGMENT_NAME.fullmatch(name)
    if match is None:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


# LLM: 段名是封段时尾行的 UTC 日期；并发写者的追加次序可能让段内出现晚一天的行，因此多留一天余量。
# 函数用途: 判断段名日期是否已整体落在保留期之外；没有保留期（策略不可读）时永远为否。
def segment_name_expired(day: date | None, age_before: float | None) -> bool:
    if day is None or age_before is None:
        return False
    return date.fromisoformat(_date_key(age_before)) - day > timedelta(days=1)


# LLM: 只读、no-follow、单链接普通文件；形状不符的对象不是本维护封存的段，抛 OSError 由调用方跳过且不改动它。
# 函数用途: 打开一个封存段并返回只读句柄与 fstat。
def open_segment(path: Path):
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    handle = os.fdopen(descriptor, "rb")
    try:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("event segment is not a single-link regular file")
    except BaseException:
        handle.close()
        raise
    return handle, info


# LLM: 只读尾窗；尾窗不足本拍余量时返回 (None, 0) 留给下一拍。缺换行、坏 JSON、缺 event_id 或时间都按坏段处理。
# 函数用途: 返回段尾一行的 (event_id, created_at 秒) 与本次读取字节数。
def segment_tail_facts(path: Path, max_bytes: int) -> tuple[tuple[str, float] | None, int]:
    handle, info = open_segment(path)
    with handle:
        amount = min(info.st_size, EVENT_SEGMENT_TAIL_WINDOW_BYTES)
        if amount > max_bytes:
            return None, 0
        offset = info.st_size - amount
        handle.seek(offset)
        tail = handle.read(amount)
    try:
        end = tail.rfind(b"\n")
        start = tail.rfind(b"\n", 0, end) + 1
        if end < 0 or end != len(tail) - 1 or (offset and start == 0):
            raise EventSegmentCorrupt("incomplete event segment tail")
        event_id, created_at = _line_facts(tail[start:end])
        if created_at is None:
            raise EventSegmentCorrupt("event segment tail has no valid created_at")
    except EventSegmentCorrupt as error:
        # 坏尾也计入本次有界读取量，不把解析失败当作零成本。
        error.scanned_bytes = amount
        raise
    return (event_id, created_at), amount


def _line_facts(line: bytes) -> tuple[str, float | None]:
    try:
        record = json.loads(line)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise EventSegmentCorrupt("invalid event segment line") from error
    event_id = record.get("event_id") if isinstance(record, dict) else None
    if not isinstance(event_id, str) or not event_id:
        raise EventSegmentCorrupt("event segment line has no event_id")
    parsed = _coerce_datetime(record.get("created_at"))
    return event_id, parsed.timestamp() if parsed is not None else None


# LLM: manifest 缺失、过大、坏 JSON、版本或字段不符都返回 None：该段只走按龄规则（更保守），不视为坏段。
# 函数用途: 读取并校验封存段旁的 manifest。
def read_segment_manifest(segment: Path) -> dict | None:
    try:
        descriptor = os.open(event_segment_manifest_path(segment),
                             os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > EVENT_SEGMENT_MANIFEST_MAX_BYTES:
                return None
            manifest = json.loads(handle.read(EVENT_SEGMENT_MANIFEST_MAX_BYTES + 1))
    except (OSError, ValueError, UnicodeError, RecursionError):
        return None
    if not isinstance(manifest, dict) or manifest.get("schema") != EVENT_SEGMENT_MANIFEST_SCHEMA:
        return None
    if manifest.get("segment") != segment.name:
        return None
    for key in ("db_identity", "first_event_id", "last_event_id"):
        if not isinstance(manifest.get(key), str) or not manifest[key]:
            return None
    for key in ("bytes", "mtime_ns"):
        if type(manifest.get(key)) is not int or manifest[key] < 0:
            return None
    return manifest


# LLM: 游标只对同名段、同一 DB 身份、同 inode/大小/mtime 有效；任何一项变了都从头读（已证明的前缀不跨文件身份继承）。
# 函数用途: 取得本段可续读的位置，没有可用游标时返回从 0 开始的新游标。
def segment_cursor(cursor: object, segment: Path, info: os.stat_result, identity: str) -> dict:
    fresh = {"segment": segment.name, "identity": identity, "ino": info.st_ino, "bytes": info.st_size,
             "mtime_ns": info.st_mtime_ns, "offset": 0, "lines": 0, "first_event_id": "", "last_event_id": ""}
    if not isinstance(cursor, dict) or any(cursor.get(key) != fresh[key] for key in
                                           ("segment", "identity", "ino", "bytes", "mtime_ns")):
        return fresh
    offset, lines = cursor.get("offset"), cursor.get("lines")
    if type(offset) is not int or type(lines) is not int or not 0 <= offset <= info.st_size or lines < 0:
        return fresh
    first, last = cursor.get("first_event_id"), cursor.get("last_event_id")
    if not isinstance(first, str) or not isinstance(last, str) or (offset and not (first and last)):
        return fresh
    return {**fresh, "offset": offset, "lines": lines, "first_event_id": first, "last_event_id": last}


# LLM: 只执行 SELECT；表里仍有的 ID 才算活。同一 DB 身份下行一旦删除不会再出现，所以已证明的前缀可以跨拍保留。
# 函数用途: 逐行读一段 [offset, 预算) 的完整行并查表，返回 (状态, 游标, 读取字节数)。
#   状态：absent（整段证毕）、live（遇到仍在表中的 ID）、partial（预算用尽）、mismatch（文件已不是 manifest 描述的那份）。
def verify_segment_absent(conn, segment: Path, manifest: dict, identity: str, cursor: object,
                          max_bytes: int) -> tuple[str, dict, int]:
    handle, info = open_segment(segment)
    with handle:
        if info.st_size != manifest["bytes"] or info.st_mtime_ns != manifest["mtime_ns"]:
            return "mismatch", {}, 0
        position = segment_cursor(cursor, segment, info, identity)
        offset = position["offset"]
        amount = min(max_bytes, info.st_size - offset)
        handle.seek(offset)
        data = handle.read(amount) if amount > 0 else b""
    scanned = len(data)
    try:
        if offset + scanned < info.st_size:
            cut = data.rfind(b"\n") + 1
            if cut == 0:
                if max_bytes >= STORAGE_LANE_SLICE_BYTES:
                    # 一整拍的默认预算都装不下这一行：它永远证明不了。
                    raise EventSegmentCorrupt("event segment line exceeds the slice byte budget")
                return "partial", position, scanned
            data = data[:cut]
        elif data and not data.endswith(b"\n"):
            raise EventSegmentCorrupt("event segment does not end with a newline")
        rows = []
        start = 0
        while start < len(data):
            end = data.index(b"\n", start)
            rows.append((_line_facts(data[start:end])[0], end + 1 - start))
            start = end + 1
    except EventSegmentCorrupt as error:
        error.scanned_bytes = scanned
        raise
    live_at = _first_live_row(conn, [event_id for event_id, _size in rows])
    proven = rows if live_at is None else rows[:live_at]
    if proven:
        if position["offset"] == 0:
            position["first_event_id"] = proven[0][0]
        position.update(offset=position["offset"] + sum(size for _event_id, size in proven),
                        lines=position["lines"] + len(proven), last_event_id=proven[-1][0])
    if live_at is not None:
        return "live", position, scanned
    if position["offset"] < info.st_size:
        return "partial", position, scanned
    if (position["first_event_id"], position["last_event_id"]) != (manifest["first_event_id"],
                                                                   manifest["last_event_id"]):
        return "mismatch", {}, scanned
    return "absent", position, scanned


def _first_live_row(conn, identifiers: list[str]) -> int | None:
    first = None
    for offset in range(0, len(identifiers), EVENT_SEGMENT_SQL_BATCH_COUNT):
        batch = identifiers[offset:offset + EVENT_SEGMENT_SQL_BATCH_COUNT]
        placeholders = ",".join("?" for _ in batch)
        present = {row[0] for row in conn.execute(
            f"SELECT event_id FROM events WHERE event_id IN ({placeholders})", batch)}
        if present:
            first = offset + next(index for index, event_id in enumerate(batch) if event_id in present)
            break
    return first


# LLM: 同文件系统内 rename，不复制、不改内容；manifest 随段一起移动；记录只含段名、原因和时间，不含事件正文。
#   名字冲突按轮转同样的有界序号探测，探测用尽则原地保留并上抛，由调用方记错误。
# 函数用途: 把坏段移入隔离目录并写一份隔离记录，返回隔离后的路径。
def quarantine_segment(segment: Path, reason: str, write) -> Path:
    directory = segment.parent / EVENT_SEGMENT_QUARANTINE_DIRNAME
    write(partial(ensure_private_dir, directory))
    stem = segment.name.removesuffix(".jsonl")
    for number in range(STORAGE_LANE_SLICE_ENTRIES + 1):
        target = directory / (f"{stem}.q{number}.jsonl" if number else segment.name)
        if not os.path.lexists(target):
            break
    else:
        raise FileExistsError(f"event segment quarantine names exhausted: {segment.name}")
    manifest = event_segment_manifest_path(segment)
    size = os.stat(segment, follow_symlinks=False).st_size
    write(partial(os.rename, segment, target))
    if os.path.lexists(manifest):
        write(partial(os.rename, manifest, event_segment_manifest_path(target)))
    write(partial(write_private_json_file_atomic_unlocked, _quarantine_record_path(target), {
        "segment": segment.name, "reason": reason, "bytes": size, "quarantined_at": time.time()}))
    write(partial(_sync_parent_directory, segment))
    return target


def _quarantine_record_path(segment: Path) -> Path:
    return segment.with_name(segment.name.removesuffix(".jsonl") + ".quarantine.json")


# 函数用途: 区分实际封存目录、缺失目录与不能访问的链接。
def _event_directory_identity(directory: Path) -> tuple[int, int] | None:
    try:
        info = directory.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return (info.st_dev, info.st_ino) if stat.S_ISDIR(info.st_mode) else None


# LLM: 支持目录描述符的平台固定已验证目录；移植路径复核同一目录身份。
# 函数用途: 惰性枚举真实封存目录，退出时关闭扫描器与目录描述符。
@contextmanager
def _event_directory_entries(directory: Path):
    identity = _event_directory_identity(directory)
    if identity is None:
        yield ()
    elif os.scandir in os.supports_fd:
        descriptor = open_directory_beneath(directory, ())
        try:
            with os.scandir(descriptor) as entries:
                yield entries
        finally:
            os.close(descriptor)
    else:
        with os.scandir(directory) as entries:
            if _event_directory_identity(directory) != identity:
                raise OSError("event directory changed during discovery")
            yield entries


# 函数用途: 判断目录项是不是普通的封存 JSONL 文件。
def _is_segment_entry(entry) -> bool:
    return entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False)


# LLM: 按需检查两处目录，找到第一条实体文件就停止，不读取段正文。
# 函数用途: 发现仅剩常规或隔离封存段的旧工作区。
def events_daily_has_segments(segment_dir: Path) -> bool:
    if _event_directory_identity(segment_dir) is None:
        return False
    for directory in (segment_dir, segment_dir / EVENT_SEGMENT_QUARANTINE_DIRNAME):
        with _event_directory_entries(directory) as entries:
            if any(_is_segment_entry(entry) for entry in entries):
                return True
    return False


# 函数用途: 记录可定位的单段错误，沿用通道回执条数上限。
def _record_legacy_segment_error(result: dict, code: str, name: str, error: Exception) -> None:
    if len(result["errors"]) < STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT:
        result["errors"].append({"code": code, "path": name, "error_type": type(error).__name__})


# 函数用途: 固定尾窗读取所使用的文件身份，排除只读访问造成的 atime 变化。
def _legacy_segment_stamp(path: Path) -> tuple[int, ...]:
    info = path.lstat()
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


# LLM: 不推断 SQL 事实，只有段名和本段尾窗共同证明过期才删除。T8-05：删除到期段或到期隔离段失败（含写门内发现段已换）
#   时 ok 为假，与有库分支删除失败报错一致；读不出、已隔离或隔离失败的段沿有库分支口径只记错误，ok 不变。
# 函数用途: 在原写门里独立清理无库工作区的过期段及已有隔离段。
def expire_legacy_event_segments_without_db(
    segment_dir: Path, *, age_before: float | None, max_bytes: int, write=None,
) -> dict:
    result = {"ok": True, "removed_segments": 0, "removed_bytes": 0, "expired_by_age": 0,
              "quarantined_segments": 0, "scanned_bytes": 0, "complete": True, "errors": []}
    if age_before is None:
        return result
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("event scan byte budget must be positive")
    identity = _event_directory_identity(segment_dir)
    if identity is None:
        return result

    # 函数用途: 进入同一原末门后复核工作目录，避免对已更换目录执行旧证明。
    def commit(operation, *, touches_quarantine=False):
        # 函数用途: 只在获准写入且目录仍一致时执行本次实际文件操作。
        def checked():
            if _event_directory_identity(segment_dir) != identity:
                raise OSError("event directory changed before commit")
            quarantine = segment_dir / EVENT_SEGMENT_QUARANTINE_DIRNAME
            if touches_quarantine and quarantine.is_symlink():
                raise OSError("event quarantine directory is a symbolic link")
            return operation()

        return checked() if write is None else write(checked)

    # 本拍刚隔离的坏段留给后续维护，隔离证据不会在同一拍被按龄删掉。
    quarantine_write = partial(commit, touches_quarantine=True)
    try:
        removed, size = expire_quarantined_segments(segment_dir, age_before, quarantine_write)
        result.update(removed_segments=removed, removed_bytes=size, expired_by_age=removed,
                      complete=removed < STORAGE_LANE_SLICE_ENTRIES)
    except OSError as error:
        result["ok"] = False
        _record_legacy_segment_error(result, "event_quarantine_expiration_failed",
                                     EVENT_SEGMENT_QUARANTINE_DIRNAME, error)
    with _event_directory_entries(segment_dir) as entries:
        names = sorted(entry.name for entry in entries if _is_segment_entry(entry)
                       and segment_name_expired(segment_day(entry.name), age_before))
    for name in names:
        remaining = max_bytes - result["scanned_bytes"]
        if remaining <= 0:
            result["complete"] = False
            break
        path = segment_dir / name
        try:
            observed = _legacy_segment_stamp(path)
            facts, scanned = segment_tail_facts(path, remaining)
        except EventSegmentCorrupt as error:
            result["scanned_bytes"] += error.scanned_bytes
            try:
                if _legacy_segment_stamp(path) != observed:
                    raise OSError("event segment changed after tail read")
                quarantine_segment(path, str(error), quarantine_write)
            except OSError as failure:
                _record_legacy_segment_error(result, "event_segment_quarantine_failed", name, failure)
            else:
                result["quarantined_segments"] += 1
                _record_legacy_segment_error(result, "event_segment_quarantined", name, error)
            continue
        except OSError as error:
            _record_legacy_segment_error(result, "event_segment_unreadable", name, error)
            continue
        result["scanned_bytes"] += scanned
        if facts is None:
            result["complete"] = False
            break
        if facts[1] >= age_before:
            continue

        # LLM: 先删伴生 manifest；中断后源段仍可重新按龄举证，原语同步父目录。
        # 函数用途: 核对同一源段并提交它和伴生 manifest 的删除。
        def remove():
            if _legacy_segment_stamp(path) != observed:
                raise OSError("event segment changed after tail read")
            unlink_file_beneath(segment_dir, (event_segment_manifest_path(path).name,))
            unlink_file_beneath(segment_dir, (name,))

        try:
            commit(remove)
        except OSError as error:
            result["ok"] = False
            _record_legacy_segment_error(result, "event_segment_expiration_failed", name, error)
        else:
            result["removed_segments"] += 1
            result["removed_bytes"] += observed[4]
            result["expired_by_age"] += 1
    return result


# LLM: 只看隔离目录里本维护命名的段；按段名日期（同一天余量）删除段及其 manifest 与隔离记录，每拍至多一页条目。
# 函数用途: 按龄删除隔离段，返回 (删除段数, 删除字节数)。
def expire_quarantined_segments(segment_dir: Path, age_before: float | None, write) -> tuple[int, int]:
    directory = segment_dir / EVENT_SEGMENT_QUARANTINE_DIRNAME
    if age_before is None:
        return 0, 0
    names = _quarantine_page(directory)
    removed = removed_bytes = 0
    for name in names:
        if not _quarantine_name_expired(name, age_before):
            continue
        path = directory / name
        size = os.stat(path, follow_symlinks=False).st_size
        for companion in (event_segment_manifest_path(path), _quarantine_record_path(path)):
            write(partial(_unlink_if_present, companion))
        write(path.unlink)
        removed += 1
        removed_bytes += size
    if removed:
        write(partial(_sync_parent_directory, directory / names[0]))
    return removed, removed_bytes


# 函数用途: 隔离目录里本维护命名的段名，排序后取一页；目录不存在时为空。
def _quarantine_page(directory: Path) -> list[str]:
    with _event_directory_entries(directory) as entries:
        names = sorted(entry.name for entry in entries if _is_segment_entry(entry))
    return names[:STORAGE_LANE_SLICE_ENTRIES]


# 函数用途: 隔离段名（可带 .qN 去重后缀）按段日期是否已整体落在保留期之外。
def _quarantine_name_expired(name: str, age_before: float | None) -> bool:
    return segment_name_expired(segment_day(re.sub(r"\.q\d+\.jsonl$", ".jsonl", name)), age_before)


# LLM: 双轨审查 D-P1-7：通道预检用的只读判定，与 expire_quarantined_segments 同一页、同一命名与按龄规则；
#   常规封存段删空后，到期的隔离段要靠它唤起执行步骤，否则再也不会按龄删除。
# 函数用途: 隔离目录的当前一页里是否有已到期的段。
def quarantined_segments_due(segment_dir: Path, age_before: float | None) -> bool:
    if age_before is None:
        return False
    return any(_quarantine_name_expired(name, age_before)
               for name in _quarantine_page(segment_dir / EVENT_SEGMENT_QUARANTINE_DIRNAME))


def _unlink_if_present(path: Path) -> None:
    path.unlink(missing_ok=True)
