# LLM: 保main归档原权限收紧/错误计数；原callback包逐entry chmod及复核标记写入，扫描门外，不创建执行权。
# 模块用途: 维护原归档存储与权限，后台调用沿同次短写门，默认入口原行为不变。

from __future__ import annotations

from ..common.json_io import (
    append_private_jsonl_records,
    append_private_jsonl_records_unlocked,
    appended_file_stat,
    jsonl_lines,
    locked_json_path,
    read_private_text,
    write_private_json_file_atomic,
    write_private_text_file_atomic,
)
from ..common.nofollow_fs import (
    NoFollowPathError,
    ensure_private_dir,
    open_private_regular,
    open_readonly_file_beneath,
    open_verified_nofollow_directory,
)

_default_append_private_jsonl_records = append_private_jsonl_records

"""JSONL storage primitives for memory hook snapshots and raw archive events.

新手说明:
这个文件只管把快照和归档事件写到固定目录。
它不决定什么时候压缩、不调用模型，也不读取配置；以后接入真实流程时，外层负责判断时机，这里负责可靠落盘。
"""

import errno
import json
import math
import os
import stat
import time
from functools import partial
from pathlib import Path
from typing import Any

from ._storage_dates import (
    _date_key,
)
from .models import CompressionSnapshot, RawMemoryEvent

# 能力在导入时固定；没有安全的目录描述符或 fchmod 时不降级成路径写。
_ARCHIVE_FD_ACCESS = (
    os.open in os.supports_dir_fd and os.scandir in os.supports_fd and os.stat in os.supports_dir_fd
    and hasattr(os, "fchmod") and all(getattr(os, flag, 0) for flag in ("O_NOFOLLOW", "O_DIRECTORY", "O_CLOEXEC"))
)


class MemoryArchiveError(RuntimeError):
    """Raised when archive writes cannot be verified after append."""


def snapshot_path_for(root: str | Path, created_at: str | int | float | None = None) -> Path:

    return Path(root) / "memory" / "hooks" / f"{_date_key(created_at)}.jsonl"


def compression_snapshot_dir(root: str | Path) -> Path:

    return Path(root) / "memory_archive" / "snapshots"


def compression_snapshot_file_for(root: str | Path, snapshot: CompressionSnapshot) -> Path:

    safe_id = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in snapshot.snapshot_id)
    return compression_snapshot_dir(root) / f"{_date_key(snapshot.created_at)}--{safe_id}.json"


def raw_event_path_for(root: str | Path, created_at: str | int | float | None = None) -> Path:

    return Path(root) / "audit" / f"{_date_key(created_at)}.jsonl"


def filter_raw_event_for_level(payload: dict[str, Any], level: int) -> dict[str, Any]:

    level = max(0, min(3, level))
    if level == 0:
        return dict(payload)
    result = dict(payload)
    if level >= 2:
        result["content_path"] = ""
    if level >= 3:
        result["content_path"] = ""
    return result


def _append_verified_jsonl_records(path: Path, records: list[dict[str, Any]], *, key: str) -> None:
    """在同一把 path 锁内一次追加几条私有 JSONL 记录，再读一次尾部，逐条核对都写进去了。"""

    ensure_private_dir(path.parent)
    if append_private_jsonl_records is _default_append_private_jsonl_records:
        def verify(descriptor, opened):
            _verify_records_exist(path, records, key=key, appended=(descriptor, opened))

        with locked_json_path(path):
            append_private_jsonl_records_unlocked(path, records, sort_keys=True, verify=verify)
        return
    append_private_jsonl_records(path, records, sort_keys=True)
    with locked_json_path(path):
        _verify_records_exist(path, records, key=key)


def append_snapshot(root: str | Path, snapshot: CompressionSnapshot) -> Path:

    path = snapshot_path_for(root, snapshot.created_at)
    _append_verified_jsonl_records(path, [snapshot.to_dict()], key="snapshot_id")
    return path


def write_compression_snapshot_file(root: str | Path, snapshot: CompressionSnapshot) -> Path:

    path = compression_snapshot_file_for(root, snapshot)
    payload = snapshot.to_dict()
    write_private_json_file_atomic(path, payload, sort_keys=True)
    _verify_json_file_payload(path, expected=payload)
    return path


def append_raw_event(root: str | Path, event: RawMemoryEvent) -> Path:

    return append_raw_events(root, [event])[0]


# 函数用途: 把一轮里的几条审计记录写进各自那天的文件，同一天的一次写完；返回写过的文件，先后不变、不重复。
def append_raw_events(root: str | Path, events: list[RawMemoryEvent]) -> list[Path]:
    days: dict[Path, list[dict[str, Any]]] = {}
    for event in events:
        record = filter_raw_event_for_level(event.to_dict(), event.archive_level)
        days.setdefault(raw_event_path_for(root, event.created_at), []).append(record)
    for path, records in days.items():
        _append_verified_jsonl_records(path, records, key="event_id")
    return list(days)


# LLM: JSONL 审计与快照尾部回读只验证刚追加的记录；从文件末尾有界切片回扫，不再回退整文件全量读取，保持完整相等校验与 LF 切分语义。
# 函数用途: 从末尾倒序核对刚写入的 JSONL 记录已完整落盘，避免每次追加都把整日大文件全量读入内存。
def _verify_records_exist(path: Path, records: list[dict[str, Any]], *, key: str, appended=None) -> None:
    """Read a JSONL file backwards once and confirm every just-written record is present.

    顺序必须是"先按 LF 切记录、再倒序"：把 reversed 结果交给 jsonl_lines 会得到
    'reversed' object has no attribute 'split'，真机上表现为子代理 runner 直接 FAILED。
    """

    expected = [(str(record.get(key) or ""), _normalized_json(record)) for record in records]
    min_tail_bytes = max(256 * 1024, sum(len(text.encode("utf-8")) for _value, text in expected) * 2 + 4096)
    tail_text = _read_tail_jsonl_text(path, min_bytes=min_tail_bytes, appended=appended)
    for value, normalized in expected:
        if tail_text is None or not _scan_verified_jsonl_lines(
            tail_text,
            key=key,
            value=value,
            normalized_expected=normalized,
        ):
            raise MemoryArchiveError(f"readback failed for {key}={value} in {path}")


# LLM: 从文件尾部有界切片读取；仅当 start > 0 时丢弃首段残行并保证切在物理 LF 之后（不破坏多字节 UTF-8），
#   当 start == 0 时完整保留第 0 行。独立读取失败返回 None，写后读取失败须保留已追加的事实和原因。
# 函数用途: 读取大 JSONL 文件尾部有界窗口内的完整行文本。
def _read_tail_jsonl_text(path: Path, *, min_bytes: int, appended=None) -> str | None:
    try:
        fd = open_private_regular(path) if appended is None else appended[0]
        with os.fdopen(fd, "rb", closefd=appended is None) as handle:
            # 写后核对必须仍是账本当前指向的文件，正文只从追加时的句柄读取。
            info = os.fstat(fd) if appended is None else appended_file_stat(path, appended[1])
            size = info.st_size
            if size <= 0:
                return None
            start = max(0, size - max(0, int(min_bytes)))
            # 新开句柄已在零位；借来的追加句柄即使读整份也要回到开头。
            if start or appended is not None:
                handle.seek(start)
            raw = handle.read(size - start)
    except OSError as exc:
        if appended is not None:
            reason = str(exc) if isinstance(exc, NoFollowPathError) else f"已追加但回读未确认，请核对原件 {path}（{exc}）"
            raise MemoryArchiveError(f"readback failed {reason}") from exc
        return None
    if start > 0:
        first_nl = raw.find(b"\n")
        if first_nl < 0:
            return None
        raw = raw[first_nl + 1 :]
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


# LLM: JSONL 记录边界只能是物理 LF；命中目标主键但内容不一致时必须立即抛 MemoryArchiveError，不能静默继续。
# 函数用途: 倒序扫描给定 JSONL 文本段，找到目标记录并完成规范化 JSON 一致性比对。
def _scan_verified_jsonl_lines(
    text: str,
    *,
    key: str,
    value: str,
    normalized_expected: str,
) -> bool:
    # JSONL 记录边界只能是物理 LF：splitlines() 会在 U+0085/U+2028/U+2029 等合法正文字符处切开记录。
    for line in reversed(jsonl_lines(text)):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if payload.get(key) != value:
            continue
        if _normalized_json(payload) != normalized_expected:
            raise MemoryArchiveError(f"readback payload mismatch for {key}={value}")
        return True
    return False


def _verify_json_file_payload(path: Path, *, expected: dict[str, Any]) -> None:
    """Ensure an authoritative JSON snapshot file can be read back exactly."""
    try:
        payload = json.loads(read_private_text(path))
    except (OSError, json.JSONDecodeError) as exc:
        raise MemoryArchiveError(f"readback failed for snapshot file {path}: {exc}") from exc
    if _normalized_json(payload) != _normalized_json(expected):
        raise MemoryArchiveError(f"readback payload mismatch for snapshot file {path}")


def _normalized_json(payload: dict[str, Any]) -> str:
    """Serialize JSON payloads into a canonical string for equality checks."""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _archive_under_configured_home(root: Path) -> Path:
    """只规范化明确配置的 Home；其下 owner 和归档各段仍交给原 no-follow 读口。"""
    if ".." in root.parts:
        raise NoFollowPathError("archive path contains a parent reference")
    configured = os.environ.get("MY_AGENT_HOME")
    if not configured:
        return root
    home = Path(configured)
    if not home.is_absolute() or not root.parent.is_relative_to(home):
        return root
    # 不能直接 resolve 归档父目录：那会把受管目录本身也当成受信锚点。
    before = home.stat()
    canonical = home.resolve(strict=True)
    if not stat.S_ISDIR(before.st_mode) or not os.path.samestat(before, canonical.stat(follow_symlinks=False)):
        raise NoFollowPathError("configured home identity unavailable")
    return canonical / root.relative_to(home)


# LLM: None保原统计/递归，原callback逐chmod取得短门，遍历门外；不跟随链接、不把撤权计作权限失败。
#   只收紧不放松：宽于 0700/0600（group/other 任一位）才 chmod；符号链接既不收紧也不进入目标；
#   chmod 失败按稳定原因码计数并继续，绝不抛给调用方。返回结构化事实：收紧数（文件/目录分开）、
#   失败数与原因码计数、跳过的符号链接数；调用方（owner 维护）原样写进维护状态。
# 函数用途: 把 owner memory_archive 目录树里已有文件的权限收紧到 0600、目录收紧到 0700（只改权限，不改内容）。
def tighten_memory_archive_permissions(archive: str | Path, *, commit_transition=None) -> dict[str, Any]:
    root = Path(archive)
    result: dict[str, Any] = {
        "tightened_count": 0,
        "tightened_files": 0,
        "tightened_directories": 0,
        "failed_count": 0,
        "failure_codes": {},
        "symlink_skipped_count": 0,
    }
    identity = _archive_identity(root)
    if identity is None:
        return result
    try:
        root = _archive_under_configured_home(root)
    except OSError as error:
        _record_archive_io_error(result, error)
        return result
    marker = root.parent / f".{root.name}.permissions-verified.json"
    if _permission_marker_valid(marker, identity, now=time.time()):
        return result
    if not _ARCHIVE_FD_ACCESS:
        _record_tighten_failure(result, "os_error")
        return result
    try:
        descriptor = open_verified_nofollow_directory(root)
    except OSError as error:
        _record_archive_io_error(result, error)
        return result
    try:
        try:
            opened = os.fstat(descriptor)
        except OSError as error:
            _record_archive_io_error(result, error)
            return result
        if (opened.st_dev, opened.st_ino) != (identity["dev"], identity["ino"]):
            _record_tighten_failure(result, "os_error")
            return result
        _tighten_tree(descriptor, result, commit_transition=commit_transition)
    finally:
        os.close(descriptor)
    if result["failed_count"] == 0 and _archive_identity(root) == identity:
        write = partial(_write_permission_marker, marker, identity)
        if commit_transition is None:
            write()
        else:
            commit_transition(write)
    return result


def _archive_identity(root: Path) -> dict[str, int] | None:
    try:
        info = root.stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            return None
        return {"dev": info.st_dev, "ino": info.st_ino}
    except OSError:
        return None


def _permission_marker_valid(marker: Path, identity: dict[str, int], *, now: float) -> bool:
    """标记只是有期限的复核凭据；有界 no-follow 读取，坏标记一律重新遍历。"""
    from ..memory_store.retention_models import MemoryRetentionPolicy

    try:
        descriptor = open_readonly_file_beneath(marker.parent, (marker.name,))
        try:
            if os.fstat(descriptor).st_size > 4096:
                return False
            payload = json.loads(os.read(descriptor, 4096))
        finally:
            os.close(descriptor)
        if not isinstance(payload, dict):
            return False
        verified_at = payload.get("verified_at")
        return (payload.get("schema_version") == "memory_archive_permissions_verified.v1"
                and all(type(payload.get(key)) is int and payload[key] == identity[key] for key in ("dev", "ino"))
                and type(verified_at) in (int, float) and math.isfinite(verified_at) and math.isfinite(now)
                and 0 <= now - verified_at < MemoryRetentionPolicy().security_audit_days * 86400)
    except Exception:
        return False


def _write_permission_marker(marker: Path, identity: dict[str, int]) -> None:
    """沿原私有原子写发布复核时间；落盘失败只使下一次维护重新遍历。"""
    try:
        write_private_text_file_atomic(marker, json.dumps({
            "schema_version": "memory_archive_permissions_verified.v1", **identity, "verified_at": time.time(),
        }, sort_keys=True))
    except OSError:
        pass


def _record_archive_io_error(result: dict[str, Any], error: OSError) -> None:
    _record_tighten_failure(result, "permission_denied" if isinstance(error, PermissionError) else "os_error")


def _open_archive_entry(
    parent_fd: int, entry: os.DirEntry[str], result: dict[str, Any],
) -> tuple[int, bool] | None:
    """只打开本级普通子项；扫描信息只用于过滤和比对，绝不据此用完整路径写权限。"""
    try:
        observed = entry.stat(follow_symlinks=False)
        if stat.S_ISLNK(observed.st_mode):
            result["symlink_skipped_count"] += 1
            return None
        directory = stat.S_ISDIR(observed.st_mode)
        if not directory and (not stat.S_ISREG(observed.st_mode) or not observed.st_mode & 0o077):
            return None
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | (os.O_DIRECTORY if directory else os.O_NONBLOCK)
        child = os.open(entry.name, flags, dir_fd=parent_fd)
        try:
            opened = os.fstat(child)
            if not os.path.samestat(observed, opened) or stat.S_IFMT(observed.st_mode) != stat.S_IFMT(opened.st_mode):
                raise OSError("archive entry changed during open")
        except BaseException:
            os.close(child)
            raise
        return child, directory
    except OSError as error:
        # O_DIRECTORY 与 O_NOFOLLOW 同用时，部分平台拒绝链接返回 ENOTDIR 而不是 ELOOP。
        link = error.errno == errno.ELOOP
        if error.errno == errno.ENOTDIR:
            try:
                link = stat.S_ISLNK(os.stat(entry.name, dir_fd=parent_fd, follow_symlinks=False).st_mode)
            except OSError:
                pass
        if link:
            result["symlink_skipped_count"] += 1
        else:
            _record_archive_io_error(result, error)
        return None


def _tighten_tree(
    descriptor: int,
    result: dict[str, Any],
    *,
    commit_transition=None,
    is_directory: bool = True,
) -> None:
    """原短写门只包单项收紧；扫描与下降共用已核实的目录 FD。回调中断不能当作扫描失败。"""
    operation = partial(_tighten_entry, descriptor, result, is_directory=is_directory)
    if commit_transition is None:
        operation()
    else:
        commit_transition(operation)
    if not is_directory:
        return
    try:
        entries = os.scandir(descriptor)
    except OSError as error:
        _record_archive_io_error(result, error)
        return
    with entries as iterator:
        while True:
            try:
                entry = next(iterator)
            except StopIteration:
                return
            except OSError as error:
                _record_archive_io_error(result, error)
                return
            opened = _open_archive_entry(descriptor, entry, result)
            if opened is None:
                continue
            child, directory = opened
            try:
                _tighten_tree(child, result, commit_transition=commit_transition, is_directory=directory)
            finally:
                os.close(child)


def _tighten_entry(descriptor: int, result: dict[str, Any], *, is_directory: bool) -> None:
    """在原写门内重看已打开对象的权限；仅通过同一描述符收紧，不重新解析名字。"""
    try:
        if not os.fstat(descriptor).st_mode & 0o077:
            return
        os.fchmod(descriptor, 0o700 if is_directory else 0o600)
    except OSError as error:
        _record_archive_io_error(result, error)
        return
    result["tightened_count"] += 1
    result["tightened_directories" if is_directory else "tightened_files"] += 1


# LLM: failure_codes 是原因码到条数的映射，稳定可断言；计数只在这里累加。
# 函数用途: 给一次收紧失败记账（失败总数 + 原因码条数）。
def _record_tighten_failure(result: dict[str, Any], code: str) -> None:
    result["failed_count"] += 1
    codes = result["failure_codes"]
    codes[code] = int(codes.get(code, 0)) + 1
