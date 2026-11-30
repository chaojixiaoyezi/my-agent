# LLM: S2-5：tool_operations 结果里的大字段（output、result_envelope、redacted_input）超过阈值时外置成不可变 blob。
#   blob 按内容 sha256 命名，写入并 fsync 之后，结算事务才提交只带回执（引用、长度、摘录）的小结果，并在同一事务登记
#   引用行（tool_operation_result_blobs）；结算事务持写锁时再确认一次 blob 仍在（清扫也只在持写锁时删），所以已提交的
#   回执不会指向被清扫掉的文件。读方按回执还原并核对长度与哈希；blob 缺失或不符时返回结构化占位，成败、副作用与重放判定
#   所需字段都不变。瘦身、删除行或人工核对改写结果时在同一事务撤掉引用并把 blob 记入待回收队列；runtime_history 车道
#   按每拍上限先清队列、再轮转检查一个目录分片，只删无引用且过了宽限期的 blob。引用表与队列随 schema 用
#   CREATE IF NOT EXISTS 补上，存量行没有外置结果，不需要回填。
# 模块用途: 外置、写入、还原与清扫工具操作结果 blob。

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..common.nofollow_fs import read_bytes_beneath, write_bytes_atomic_beneath
from ..settings.defaults import default_config_int

TOOL_RESULT_BLOB_SCHEMA = "tool_result_blob.v1"
# 回执里保留的 output 开头字符数：只给 blob 读不到时的占位和排障用，不参与还原。
TOOL_RESULT_PREVIEW_CHARS = 1_000
# 写入或复用 blob 之后这么久内，没有引用也不清扫：覆盖“blob 已写、结算尚未提交”的窗口与时钟抖动。
TOOL_RESULT_BLOB_GRACE_SECONDS = 24 * 60 * 60
_DIRECTORY = ("data", "tool_operation_results")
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
    return (*_DIRECTORY, digest[:2], digest + ".json")


def _placeholder(key: str) -> Any:
    return "" if key == "output" else {}


# LLM: 只看三项大字段合起来的规范 JSON 长度（字符）；不到阈值原样返回，已外置的结果不会二次外置。
# 函数用途: 把超过阈值的结果拆成“带回执的小结果 + 待写 blob”。
def externalize_tool_result(result: Any, *, min_chars: int | None = None) -> tuple[Any, ToolResultBlob | None]:
    if not isinstance(result, dict) or "externalized" in result:
        return result, None
    fields = [key for key in _FIELDS if key in result]
    if not fields:
        return result, None
    limit = default_config_int("tool_output_externalize_min_chars") if min_chars is None else int(min_chars)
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


def _blob_matches(owner_home: Path, blob: ToolResultBlob) -> bool:
    try:
        data = read_bytes_beneath(owner_home, _parts(blob.digest))
    except OSError:
        return False
    return data is not None and len(data) == len(blob.data) and hashlib.sha256(data).hexdigest() == blob.digest


# LLM: 同内容已在且校验相符时只续宽限期（mtime），不重写；否则私有原子写并刷文件与父目录。调用方在结算写事务之外调用。
# 函数用途: 写入（或复用）一份外置正文，返回时它已落盘。
def write_tool_result_blob(owner_home: str | Path, blob: ToolResultBlob) -> None:
    home = Path(owner_home)
    if _blob_matches(home, blob):
        try:
            os.utime(home.joinpath(*_parts(blob.digest)))
            return
        except FileNotFoundError:
            pass
    write_bytes_atomic_beneath(home, _parts(blob.digest), blob.data)


# LLM: 只在持 runtime.db 写锁的结算事务里、终态 CAS 成功之后调用：清扫也只在持写锁时删文件，此刻看到的就是提交时的
#   事实；缺失（被清扫或被外部删掉）时在锁内补写，宁可多一次写也不提交悬空引用。引用行与 outcome_json 同事务提交。
# 函数用途: 结算提交前确认回执引用的 blob 仍在，并登记该操作的引用。
def commit_tool_result_blob(conn, owner_home: str | Path, operation_id: str, blob: ToolResultBlob) -> None:
    home = Path(owner_home)
    blob_path = home.joinpath(*_parts(blob.digest))
    try:
        present = os.stat(blob_path).st_size == len(blob.data)
    except FileNotFoundError:
        present = False
    if present:
        try:
            os.utime(blob_path)
        except OSError:
            pass
    else:
        write_bytes_atomic_beneath(home, _parts(blob.digest), blob.data)
    conn.execute(
        "INSERT INTO tool_operation_result_blobs(operation_id, blob_ref, bytes) VALUES (?, ?, ?) "
        "ON CONFLICT(operation_id) DO UPDATE SET blob_ref=excluded.blob_ref, bytes=excluded.bytes",
        (operation_id, blob.ref, len(blob.data)),
    )


def _restore(result: dict, receipt: dict, owner_home: Path) -> str:
    ref = receipt.get("ref")
    digest = ref[7:] if isinstance(ref, str) and ref.startswith("sha256:") else ""
    fields = receipt.get("fields")
    if (not _DIGEST.fullmatch(digest) or type(receipt.get("bytes")) is not int
            or not isinstance(fields, list) or not fields or any(key not in _FIELDS for key in fields)):
        return "invalid_receipt"
    try:
        data = read_bytes_beneath(owner_home, _parts(digest))
    except OSError:
        return "unreadable"
    if data is None:
        return "missing"
    if len(data) != receipt["bytes"] or hashlib.sha256(data).hexdigest() != digest:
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


def _unlink_stale(home: Path, digest: str, cutoff: float) -> tuple[bool, int, float | None]:
    """返回 (是否删掉, 释放字节, 宽限期内的 mtime)：mtime 仍在宽限期内（刚写入或刚被复用）时不删并带回该 mtime，
    已不在返回 (False, 0, None)，删掉返回 (True, 字节数, None)。"""
    path = home.joinpath(*_parts(digest))
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False, 0, None
    if info.st_mtime >= cutoff:
        return False, 0, info.st_mtime
    try:
        os.unlink(path)
    except FileNotFoundError:
        return False, 0, None
    return True, info.st_size, None


# LLM: 把候选查询与活跃引用读取放在短读查询中，文件系统 listdir / lstat / unlink 全部放在 BEGIN IMMEDIATE
#   写锁之外，最后仅对确认要更新或出队的孤儿行开启亚毫秒级 BEGIN IMMEDIATE 提交（若调用方已在外部显式开启写事务，
#   则保持原事务边界不提前 commit）。引用表缺失时一个都不删。游标=轮次*256+分片，只随分片检查前进。
# 函数用途: 回收一批无引用的过期 blob，返回 (游标, 待回收队列是否已清空, 检查数, 删除数, 释放字节)。
def sweep_tool_result_blobs(conn, owner_home: str | Path, *, cursor: int, max_files: int,
                            now: float) -> tuple[int, bool, int, int, int]:
    if not _ref_table_present(conn):
        return cursor, True, 0, 0, 0
    home, cutoff = Path(owner_home), now - TOOL_RESULT_BLOB_GRACE_SECONDS
    queue = [row[0] for row in conn.execute(
        "SELECT blob_ref FROM tool_operation_result_blob_orphans WHERE orphaned_at < ? "
        "ORDER BY orphaned_at, blob_ref LIMIT ?", (cutoff, max_files)).fetchall()]
    complete, items, deleted, released = len(queue) < max_files, 0, 0, 0
    referenced = _referenced(conn, queue)
    refreshed_updates: list[tuple[float, str]] = []
    queue_deletes: list[tuple[str]] = []
    for ref in queue:
        items += 1
        digest = ref[7:] if ref.startswith("sha256:") else ""
        if ref not in referenced and _DIGEST.fullmatch(digest):
            removed, size, refreshed = _unlink_stale(home, digest, cutoff)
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
        directory = tool_result_blob_root(home) / f"{shard:02x}"
        try:
            names = sorted(name for name in os.listdir(directory)
                           if name.endswith(".json") and _DIGEST.fullmatch(name[:-5]) and name.startswith(f"{shard:02x}"))
        except FileNotFoundError:
            names = []
        if names:
            start = (cursor // 256 * budget) % len(names)
            names = (names[start:] + names[:start])[:budget]
        referenced = _referenced(conn, ["sha256:" + name[:-5] for name in names])
        for name in names:
            items += 1
            if "sha256:" + name[:-5] in referenced:
                continue
            removed, size, _refreshed = _unlink_stale(home, name[:-5], cutoff)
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
    return cursor, complete, items, deleted, released
