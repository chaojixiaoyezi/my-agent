"""外置、还原与清扫工具操作结果。段写入和结算使用段锁，旧散文件维护使用分片锁。"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..common.nofollow_fs import read_bytes_beneath
from ..settings.defaults import default_config_int
from . import tool_result_segments as segments
from .schema import ensure_tool_result_blob_schema_generation
from .tool_result_segments import (
    compact_legacy_tool_result_blobs_slice as compact_legacy_tool_result_blobs_slice,
)
from .tool_result_segments import (
    unpack_segments_to_legacy as unpack_segments_to_legacy,
)

TOOL_RESULT_BLOB_SCHEMA = "tool_result_blob.v1"
# 回执里保留的 output 开头字符数：只给 blob 读不到时的占位和排障用，不参与还原。
TOOL_RESULT_PREVIEW_CHARS = 1_000
# 写入或复用 blob 之后这么久内，没有引用也不清扫：覆盖“blob 已写、结算尚未提交”的窗口与时钟抖动。
TOOL_RESULT_BLOB_GRACE_SECONDS = 24 * 60 * 60
_DIRECTORY = segments.ROOT
_FIELDS = ("output", "result_envelope", "redacted_input")
_DIGEST = re.compile(r"[0-9a-f]{64}")


# 类用途: 一份待写入的外置正文（规范 JSON 字节与其 sha256）。
@dataclass(frozen=True)
class ToolResultBlob:
    digest: str
    data: bytes

    @property
    def ref(self) -> str:
        return "sha256:" + self.digest


def tool_result_blob_root(owner_home: str | Path) -> Path:
    """runtime.db 在 owner home 根；blob 放在同一 owner home 的 data/ 下（宿主状态，模型工具不能写）。"""
    return Path(owner_home).joinpath(*_DIRECTORY)


def _parts(digest: str) -> tuple[str, ...]:
    return segments.legacy_parts(digest)


def _blob_shard_lock(owner_home: Path, shard: str):
    """同一分片（256 桶）共用一把跨进程文件锁；与写事务共用时严格遵守 分片锁 -> SQLite 写锁，绝不反向。"""
    return segments.legacy_lock(owner_home, shard)


def _placeholder(key: str) -> Any:
    return "" if key == "output" else {}


# LLM: B2 rtdb：runtime.db 行内只留预览大小的结果正文，与工具输出归档同一口径：超过 tool_output_preview_chars
#   （正文移到引用后面时就地保留的预览字符数）的正文移进 blob。原先借用的 tool_output_externalize_min_chars（32000）
#   是模型上下文外置门槛，高于生产几乎全部结果（均值约 8.9 KB、最大约 80 KB），外置几乎从不触发，正文一直内联。
#   约 4000 字符也让一行基本落在一个 4 KiB 页内，扫描终态历史不再沿溢出页链读整段正文。
# 函数用途: 返回 runtime.db 工具结果行内正文（三项大字段合计）的字符上限。
def tool_result_inline_max_chars() -> int:
    return default_config_int("tool_output_preview_chars")


# LLM: 只看三项大字段合起来的规范 JSON 长度（字符）；不到阈值原样返回，已外置的结果不会二次外置。
# 函数用途: 把超过阈值的结果拆成“带回执的小结果 + 待写 blob”。
def externalize_tool_result(result: Any, *, min_chars: int | None = None) -> tuple[Any, ToolResultBlob | None]:
    if not isinstance(result, dict) or "externalized" in result:
        return result, None
    fields = [key for key in _FIELDS if key in result]
    if not fields:
        return result, None
    limit = tool_result_inline_max_chars() if min_chars is None else int(min_chars)
    text = json.dumps({key: result[key] for key in fields}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if limit <= 0 or len(text) < limit:
        return result, None
    data = text.encode("utf-8")
    blob = ToolResultBlob(hashlib.sha256(data).hexdigest(), data)
    output = result.get("output")
    slim = {**result, **{key: _placeholder(key) for key in fields}}
    slim["externalized"] = {
        "schema": TOOL_RESULT_BLOB_SCHEMA, "ref": blob.ref, "bytes": len(data), "fields": fields,
        "preview": output[:TOOL_RESULT_PREVIEW_CHARS] if isinstance(output, str) else "",
    }
    return slim, blob


def write_tool_result_blob(owner_home: str | Path, blob: ToolResultBlob, *, period: str = "day",
                           max_bytes: int = segments.MAX_BYTES) -> None:
    home = Path(owner_home)
    with segments.segment_lock(home):
        segments.store_under_segment_lock(home, blob.digest, blob.data, period=period, max_bytes=max_bytes)


@contextmanager
def locked_tool_result_blob_commit(owner_home: str | Path, blob: ToolResultBlob, *, period: str = "day",
                                  max_bytes: int = segments.MAX_BYTES):
    home = Path(owner_home)
    with segments.segment_lock(home):
        segments.store_under_segment_lock(home, blob.digest, blob.data, period=period, max_bytes=max_bytes)
        yield


def commit_tool_result_blob(
    conn,
    owner_home: str | Path,
    operation_id: str,
    blob: ToolResultBlob,
    *,
    shard_locked: bool = False,
) -> None:
    if not shard_locked:
        if conn.in_transaction:
            segments.pin_prepared(Path(owner_home), blob.digest)
        else:
            with locked_tool_result_blob_commit(owner_home, blob):
                commit_tool_result_blob(conn, owner_home, operation_id, blob, shard_locked=True)
            return
    ensure_tool_result_blob_schema_generation(conn)
    conn.execute(
        "INSERT INTO tool_operation_result_blobs(operation_id, blob_ref, bytes) VALUES (?, ?, ?) "
        "ON CONFLICT(operation_id) DO UPDATE SET blob_ref=excluded.blob_ref, bytes=excluded.bytes",
        (operation_id, blob.ref, len(blob.data)),
    )


class ToolResultBodyCorrupt(OSError):
    """已申请的正文有存储证据，但完整性校验失败。"""


def read_tool_result_body(owner_home: Path, digest: str) -> bytes | None:
    """段或索引故障时仍尝试旧副本；两处均不可用时保留真实错误供归档重试。"""
    packed_error = None
    try:
        data = segments.read_packed(owner_home, digest)
        if data is not None:
            return data
    except (OSError, ValueError, sqlite3.Error) as exc:
        packed_error = exc
    data = read_bytes_beneath(owner_home, _parts(digest))
    if data is not None and hashlib.sha256(data).hexdigest() != digest:
        raise ToolResultBodyCorrupt("工具结果老副本摘要不一致")
    if data is None and isinstance(packed_error, segments.DamagedFrame):
        raise ToolResultBodyCorrupt(str(packed_error)) from packed_error
    if data is None and packed_error is not None:
        raise OSError("工具结果段不可读且缺少老副本") from packed_error
    return data


def tool_result_body_present(owner_home: Path, digest: str) -> bool:
    # 缺失补封的预检仅查索引/文件元数据；实际归档仍需验证段头、正文和摘要。
    if segments.indexed_or_uncertain(owner_home, digest):
        return True
    try:
        return stat.S_ISREG(owner_home.joinpath(*_parts(digest)).lstat().st_mode)
    except OSError:
        return False


def _restore(result: dict, receipt: dict, owner_home: Path) -> str:
    ref = receipt.get("ref")
    digest = ref[7:] if isinstance(ref, str) and ref.startswith("sha256:") else ""
    fields = receipt.get("fields")
    if (not _DIGEST.fullmatch(digest) or type(receipt.get("bytes")) is not int
            or not isinstance(fields, list) or not fields or any(key not in _FIELDS for key in fields)):
        return "invalid_receipt"
    try:
        data = read_tool_result_body(owner_home, digest)
    except ToolResultBodyCorrupt:
        return "corrupt"
    except OSError:
        return "unreadable"
    if data is None:
        return "missing"
    if len(data) != receipt["bytes"]:
        return "corrupt"
    try:
        body = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return "corrupt"
    if not isinstance(body, dict) or sorted(body) != sorted(fields):
        return "corrupt"
    result.update(body)
    return ""


# LLM: 还原成功时与外置前的结果逐字段相同（回执键去掉）；失败时 output 是带摘录的占位说明、result_envelope 只含
#   externalized_unavailable，回执保留，ok/effect_outcome/handler_executed 等原样——重放得到“成功但正文不可用”，不会重做。
# 函数用途: 按回执还原外置字段；没有回执的结果原样返回。
def rehydrate_tool_result(result: Any, owner_home: str | Path) -> Any:
    receipt = result.get("externalized") if isinstance(result, dict) else None
    if not isinstance(receipt, dict):
        return result
    restored = dict(result)
    reason = _restore(restored, receipt, Path(owner_home))
    if not reason:
        restored.pop("externalized", None)
        return restored
    preview = receipt.get("preview") if isinstance(receipt.get("preview"), str) else ""
    restored["output"] = (
        f"[工具原输出已外置保存，但现在无法读取（{reason}，{receipt.get('ref')}，{receipt.get('bytes')} 字节）；"
        "这次操作的成败与副作用事实不变，不要据此重复执行。下面是开头摘录]\n" + preview
    )
    restored["result_envelope"] = {"externalized_unavailable": {
        "reason": reason, "ref": receipt.get("ref"), "bytes": receipt.get("bytes")}}
    if "redacted_input" in (receipt.get("fields") or ()):
        restored["redacted_input"] = {}
    return restored


# LLM: runtime.db 位于 owner home 根；没有库路径的替身仓库（测试或旧调用方）不还原，结果原样返回。
# 函数用途: 按仓库所在 owner home 还原结果里的外置字段。
def rehydrate_repository_result(repo: Any, result: Any) -> Any:
    db_path = getattr(repo, "db_path", None)
    return rehydrate_tool_result(result, Path(db_path).parent) if db_path else result


def _ref_table_present(conn) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tool_operation_result_blobs'"
                        ).fetchone() is not None


def _chunks(values: tuple, size: int = 500):
    for start in range(0, len(values), size):
        yield values[start:start + size]


# LLM: 与改写或删除结果的语句同事务调用：引用移进待回收队列（记下成为孤儿的时刻）再删掉，清扫按队列回收，量与新增孤儿
#   成正比，不必每次扫全目录。引用表还没建（存量库尚未经普通仓库升级）时没有可删的引用。
# 函数用途: 结果被瘦身、删除或替换后，撤掉这些操作的 blob 引用并把 blob 记为待回收。
def forget_tool_result_blobs(conn, operation_ids, *, now: float | None = None) -> None:
    ids = tuple(dict.fromkeys(str(value) for value in operation_ids))
    if not ids or not _ref_table_present(conn):
        return
    current = time.time() if now is None else float(now)
    for chunk in _chunks(ids):
        slots = ",".join("?" for _ in chunk)
        conn.execute(
            "INSERT INTO tool_operation_result_blob_orphans(blob_ref, orphaned_at) "
            f"SELECT blob_ref, ? FROM tool_operation_result_blobs WHERE operation_id IN ({slots}) "
            "ON CONFLICT(blob_ref) DO UPDATE SET orphaned_at=MAX(orphaned_at, excluded.orphaned_at)",
            (current, *chunk))
        conn.execute(f"DELETE FROM tool_operation_result_blobs WHERE operation_id IN ({slots})", chunk)


def _referenced(conn, refs) -> set[str]:
    found = set()
    for chunk in _chunks(tuple(refs)):
        found.update(row[0] for row in conn.execute(
            f"SELECT DISTINCT blob_ref FROM tool_operation_result_blobs WHERE blob_ref IN ({','.join('?' for _ in chunk)})",
            chunk).fetchall())
    return found


def _unlink_stale(home: Path, digest: str, cutoff: float, *,
                  unlink_grace_seconds: float | None = None) -> tuple[bool, int, float | None]:
    """返回 (是否删掉, 释放字节, 宽限期内的 mtime)：mtime 仍在宽限期内（刚写入或刚被复用）时不删并带回该 mtime，
    已不在返回 (False, 0, None)，删掉返回 (True, 字节数, None)。"""
    return segments.unlink_expired_legacy(home, digest, cutoff, cutoff + TOOL_RESULT_BLOB_GRACE_SECONDS,
                                         unlink_grace_seconds=unlink_grace_seconds)


# LLM: 候选查询、分片目录枚举、分片跨进程锁下的引用复查与 lstat/unlink 均在 BEGIN IMMEDIATE 写锁之外执行；
#   分片锁内绝不发起 BEGIN IMMEDIATE（只做只读 SELECT 复查，维持单一锁序），释放分片锁后再开亚毫秒级写事务更新
#   或出队孤儿行（若调用方已在外部开启写事务，则保持原事务边界）。引用表缺失时一个都不删。游标=轮次*256+分片。
# 函数用途: 回收一批无引用的过期 blob，返回 (游标, 待回收队列是否已清空, 检查数, 删除数, 释放字节)。
def sweep_tool_result_blobs(conn, owner_home: str | Path, *, cursor: int, max_files: int,
                            now: float, unlink_grace_seconds: float | None = None) -> tuple[int, bool, int, int, int]:
    segments.validate_unlink_grace(unlink_grace_seconds)
    if not _ref_table_present(conn):
        return cursor, True, 0, 0, 0
    if conn.in_transaction:
        return cursor, False, 0, 0, 0
    home, cutoff = Path(owner_home), now - TOOL_RESULT_BLOB_GRACE_SECONDS
    queue = [row[0] for row in conn.execute(
        "SELECT blob_ref FROM tool_operation_result_blob_orphans WHERE orphaned_at < ? "
        "ORDER BY orphaned_at, blob_ref LIMIT ?", (cutoff, max_files)).fetchall()]
    complete, items, deleted, released = len(queue) < max_files, 0, 0, 0
    referenced = _referenced(conn, queue)
    refreshed_updates: list[tuple[float, str]] = []
    queue_deletes: list[tuple[str]] = []
    root_exists = tool_result_blob_root(home).is_dir()
    queued_by_shard: dict[str, list[tuple[str, str]]] = {}
    for ref in queue:
        items += 1
        digest = ref[7:] if ref.startswith("sha256:") else ""
        if ref in referenced or not _DIGEST.fullmatch(digest) or not root_exists:
            queue_deletes.append((ref,))
        else:
            queued_by_shard.setdefault(digest[:2], []).append((ref, digest))
    for shard_hex, entries in queued_by_shard.items():
        if not (tool_result_blob_root(home) / shard_hex).is_dir():
            queue_deletes.extend((ref,) for ref, _ in entries)
            continue
        with _blob_shard_lock(home, shard_hex):
            live_refs = _referenced(conn, [ref for ref, _ in entries])
            for ref, digest in entries:
                if ref in live_refs:
                    queue_deletes.append((ref,))
                    continue
                removed, size, refreshed = _unlink_stale(home, digest, cutoff,
                                                         unlink_grace_seconds=unlink_grace_seconds)
                if refreshed is not None:
                    # 双轨审查 D-P1-4：宽限期内被复用刷新了 mtime（复用方可能还没提交引用）。入队时刻顺延到该 mtime，
                    #   让它离开队首，宽限期满后再判；不顺延就一直排在队首，占满每片额度，后面的孤儿与分片清扫都轮不到。
                    refreshed_updates.append((min(refreshed, now), ref))
                    continue
                deleted, released = deleted + removed, released + size
                queue_deletes.append((ref,))
    budget = max_files - items
    if budget > 0:
        shard = cursor % 256
        names = segments.legacy_sweep_page(home, shard, budget)
        items += len(names)
        if names:
            referenced = _referenced(conn, ["sha256:" + name[:-5] for name in names])
            candidates = [name[:-5] for name in names if "sha256:" + name[:-5] not in referenced]
            if candidates:
                with _blob_shard_lock(home, f"{shard:02x}"):
                    live_refs = _referenced(conn, ["sha256:" + digest for digest in candidates])
                    for digest in candidates:
                        if "sha256:" + digest in live_refs:
                            continue
                        removed, size, _refreshed = _unlink_stale(home, digest, cutoff,
                                                                 unlink_grace_seconds=unlink_grace_seconds)
                        deleted, released = deleted + removed, released + size
        cursor += 1
    if refreshed_updates or queue_deletes:
        owns_tx = not getattr(conn, "in_transaction", False)
        if owns_tx:
            conn.execute("BEGIN IMMEDIATE")
        try:
            if refreshed_updates:
                conn.executemany(
                    "UPDATE tool_operation_result_blob_orphans SET orphaned_at=MAX(orphaned_at, ?) "
                    "WHERE blob_ref=?",
                    refreshed_updates,
                )
            if queue_deletes:
                conn.executemany(
                    "DELETE FROM tool_operation_result_blob_orphans WHERE blob_ref=?",
                    queue_deletes,
                )
            if owns_tx:
                conn.commit()
        except BaseException:
            if owns_tx and getattr(conn, "in_transaction", False):
                conn.rollback()
            raise
    checked, removed, size = segments.sweep_segment(conn, home, cutoff, now, max_files - items)
    return cursor, complete and not checked, items + checked, deleted + removed, released + size
