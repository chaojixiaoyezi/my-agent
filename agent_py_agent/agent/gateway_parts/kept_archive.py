# LLM: 段文件与登记表沿用终态合包的格式（1208 也读得懂）：先写段并落盘，再在同一笔提交里登记位置、删掉库里的行。
#   中断在提交之前，库里的行原样还在，段里多出来的那几帧没有登记、提交位是 0，谁也不会读到。
# 模块用途: 网关库里满七天的请求记录整组归档：终态、展示、答复、确认、进度流和输入回执一起搬进按天的段文件。
from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass
from pathlib import Path

from ..common.json_io import locked_json_path
from ..common.nofollow_fs import open_directory_beneath, open_readonly_file_beneath
from ..contracts.storage_lane_budget import cold_segment_bucket
from ..observability.segment_io import sync_directory
from ..runtime_errors import DataCorruptionError
from ..user_space import kept_files
from .paths import GatewayPaths
from .runtime_file_retention import (
    _COMMIT_PREFIX,
    _ROW,
    _SEGMENTS,
    _append,
    _frame,
    _legacy_unlink_permission,
    _matching_consumed_input_payload,
    _read_row,
    _segment_index,
    _terminal_timestamp,
)
from .standalone_sources import StandaloneSourceUnproven

# 同一次请求在库里的全部记录：类、归档里的目录、文件名的尾巴。
_TERMINAL = ("gateway_request_terminal", "requests/terminal", ".json")
_COMPANIONS = (
    ("gateway_request_done", "requests/done", ".json"),
    ("gateway_request_failed", "requests/failed", ".json"),
    ("gateway_response", "responses", ".json"),
    ("gateway_terminal_complete", "projection_state/terminal_complete", ".json"),
    ("gateway_chunk_done", "requests/done", ".chunks.jsonl"),
    ("gateway_chunk_failed", "requests/failed", ".chunks.jsonl"),
    ("gateway_input_receipt", "input_receipts", ".json"),
)
_GROUP = (_TERMINAL, *_COMPANIONS)
_QUEUES = ("gateway_request_pending", "gateway_request_processing")
_STREAMS = {"gateway_chunk_done": "requests/done", "gateway_chunk_failed": "requests/failed"}
# 晚一小时归档没有差别，攒成一批，段文件和库各落盘一次。
# measured: 2026-12-24 测试机上 800 次请求（1000 人一小时的量）分 25 批共 2.1 秒，一批 80 毫秒，其中占着库不到 55 毫秒
_ROUND_INTERVAL_SECONDS = 3600.0
# 终态早已归档、自己还留在库里的只会是升级前的旧请求，一天找一遍。
# measured: 2026-12-24 库里有 14 万次请求时找一遍只翻索引，共 1.1 秒，分 1377 页
_LEFTOVER_INTERVAL_SECONDS = 86400.0
# measured: 2026-12-24 一次请求的全部记录 40-45 KB，32 次约 1.4 MB
_PAGE_ROWS = 32
# measured: 2026-12-24 归档单批字节上限；同上，正文特别大的请求按字节提前收成一批
_BATCH_BYTES = 4 * 1024 * 1024
# measured: 2026-12-24 遗留终态扫描每页行数；一页平均 0.8 毫秒，最长 1.7 毫秒
_LEFTOVER_PAGE_ROWS = 512


@dataclass
class _Round:
    """一轮走到哪里：先按结束时间过满期的终态，再（一天一次）找自己留下来的记录。"""

    terminal: tuple[int, str] | None = (0, "")
    leftover: tuple[int, str] | None = (0, "")
    takes_leftovers: bool = True
    next_at: float = 0.0
    next_leftover_at: float = 0.0


_ROUNDS: dict[str, _Round] = {}


@dataclass(frozen=True)
class _Group:
    request_id: str
    rows: dict[tuple[str, str], tuple[bytes, int, int]]
    expected: dict[tuple[str, str], int]


def kept_round_due(paths: GatewayPaths, now: float) -> bool:
    """这个网关现在要不要归档；上一轮走完之后隔一个间隔再开下一轮。"""
    return now >= _ROUNDS.setdefault(str(paths.root), _Round()).next_at


# LLM: 电脑睡一觉，两轮之间可以隔好几个小时。这一轮没带上的，到期时刻不往后推，下一轮补上；不然每天都睡过那一刻就永远轮不到。
# 函数用途: 这一轮走完了：定下一轮的时刻，以及下一轮要不要带上每天一次的“找自己留下来的记录”。
def finish_kept_round(paths: GatewayPaths, now: float) -> None:
    position = _ROUNDS[str(paths.root)]
    leftover_at = now + _LEFTOVER_INTERVAL_SECONDS if position.takes_leftovers else position.next_leftover_at
    next_at = now + _ROUND_INTERVAL_SECONDS
    due = leftover_at <= next_at
    _ROUNDS[str(paths.root)] = _Round(leftover=(0, "") if due else None, takes_leftovers=due,
                                      next_at=next_at, next_leftover_at=leftover_at)


def archive_kept_rows(
    paths: GatewayPaths, result: dict, *, before: float, now: float, period: str, max_bytes: int, max_entries: int,
    deadline: float, unlink_guard: Callable[[float | None], AbstractContextManager[bool]] | None,
) -> bool:
    """归档一片，返回这一轮的库内记录是不是都走完了。"""
    position = _ROUNDS[str(paths.root)]
    while (names := _next_page(paths.root, position, int(before * 1_000_000_000))) is not None:
        for batch in _batches(paths, names, before, result):
            _publish(paths, batch, result, now=now, period=period, max_bytes=max_bytes, unlink_guard=unlink_guard)
        if result["scanned_entries"] >= max_entries or time.monotonic() >= deadline:
            return False
    return True


def _next_page(root: Path, position: _Round, cutoff_ns: int) -> list[str] | None:
    """下一页请求编号，位置同时往前移；两段都走完返回 None。"""
    if position.terminal is not None:
        with kept_files.read_connection(root) as conn:
            rows = conn.execute(
                "SELECT mtime_ns, key FROM kept_files INDEXED BY idx_kept_files_terminal_time "
                "WHERE family = 'gateway_request_terminal' AND pending = 0 AND mtime_ns < ? AND (mtime_ns, key) > (?, ?) "
                "ORDER BY mtime_ns, key LIMIT ?", (cutoff_ns, *position.terminal, _PAGE_ROWS),
            ).fetchall()
        position.terminal = (int(rows[-1][0]), str(rows[-1][1])) if rows else None
        return [str(row[1]).removesuffix(".json") for row in rows]
    if position.leftover is None:
        return None
    index, after = position.leftover
    if index == len(_COMPANIONS):
        position.leftover = None
        return None
    family, _, suffix = _COMPANIONS[index]
    with kept_files.read_connection(root) as conn:
        rows = conn.execute(
            "SELECT r.key, EXISTS(SELECT 1 FROM kept_files t WHERE t.family = 'gateway_request_terminal' "
            "AND t.key = substr(r.key, 1, length(r.key) - ?) || '.json') "
            "FROM kept_files r WHERE r.family = ? AND r.key > ? ORDER BY r.key LIMIT ?",
            (len(suffix), family, after, _LEFTOVER_PAGE_ROWS),
        ).fetchall()
    position.leftover = (index, str(rows[-1][0])) if rows else (index + 1, "")
    return [str(key).removesuffix(suffix) for key, has_terminal in rows if not has_terminal]


def _batches(paths: GatewayPaths, names: list[str], before: float, result: dict) -> Iterator[list[_Group]]:
    batch, size = [], 0
    for request_id in names:
        result["scanned_entries"] += 1
        try:
            group = _group(paths, request_id, before)
        except (OSError, ValueError, DataCorruptionError, StandaloneSourceUnproven) as exc:
            result["errors"].append({"path": f"requests/terminal/{request_id}.json", "reason": type(exc).__name__})
            continue
        if group is None:
            result["skipped"] += 1
            continue
        batch.append(group)
        size += sum(len(row[0]) for row in group.rows.values())
        if size >= _BATCH_BYTES:
            yield batch
            batch, size = [], 0
    if batch:
        yield batch


def _group(paths: GatewayPaths, request_id: str, before: float) -> _Group | None:
    """这次请求可以归档的记录；还在处理、没结清或没满期的一条也不动，返回 None。"""
    from .owner_retention import _aged_archived_terminal, gateway_terminal_exists
    from .recovery import _terminal_projection_current_marker

    name = f"{request_id}.json"
    rows = kept_files.read_batch(paths.root, _items(request_id))
    expected = {item: row[2] for item, row in rows.items()}
    if any(family in _QUEUES for family, _ in rows):
        return None
    receipt = rows.pop(("gateway_input_receipt", name), None)
    terminal = rows.get(("gateway_request_terminal", name))
    if terminal is not None:
        marker = _terminal_projection_current_marker(paths, paths.terminal / name)
        settled = (marker is not None and marker.get("capability_closeout_pending", False) is False
                   and _aged_archived_terminal(json.loads(terminal[0]), request_id, before))
    else:
        # 没有终态、归档里也找不到的答复留给原请求的恢复，不动它。
        settled = (all(row[1] < before * 1_000_000_000 for row in rows.values())
                   and bool(rows) and gateway_terminal_exists(paths, name))
    ready = rows if settled else {}
    streams = [item for item in ready if item[0] in _STREAMS]
    if streams and (_older_copy_read_first(paths, request_id, ready)
                    or _stream_still_read(paths, request_id,
                                          [paths.root / _STREAMS[family] / leaf for family, leaf in streams])):
        for item in streams:
            del ready[item]
    if receipt is not None and _receipt_consumed(paths, name, receipt[0], before):
        ready[("gateway_input_receipt", name)] = receipt
    return _Group(request_id, ready, expected) if ready else None


# 函数用途: 归档里先找 done 再找 failed；里面已有一份内容不同的 done 时，failed 这一份一归档就读不到了，留在库里。
def _older_copy_read_first(paths: GatewayPaths, request_id: str, ready: dict) -> bool:
    from .progress_reader import _read_sealed_progress

    leaf = f"{request_id}.chunks.jsonl"
    if (failed := ready.get(("gateway_chunk_failed", leaf))) is None:
        return False
    older = _read_sealed_progress(paths, [paths.done / leaf])
    return older is not None and older[0] != failed[0]


# LLM: 续看答复在归档里也读得到；直接读原来位置的只有两处：旧审批回执拿流的末尾算自己的期限，还没消费的输入引用着这个回合。
# 函数用途: 这次请求的进度流是不是还有人要到原来的位置去读，有就先留在库里，每天再看一遍。
def _stream_still_read(paths: GatewayPaths, request_id: str, streams: list[Path]) -> bool:
    from .io import gateway_turn_input_refs_absent
    from .permission_bridge import progress_tail_has_dependent_receipt

    return (any(progress_tail_has_dependent_receipt(paths, request_id, stream) for stream in streams)
            or not gateway_turn_input_refs_absent(paths, request_id))


def _receipt_consumed(paths: GatewayPaths, name: str, raw: bytes, before: float) -> bool:
    try:
        receipt = json.loads(raw)
        if not isinstance(receipt, dict):
            return False
        consumed_at = _terminal_timestamp(paths, "input_receipts", paths.root / "input_receipts" / name, receipt)
    # keep: 这一版读不懂的回执原样留在库里，同一次请求的其他记录照常归档。
    except (ValueError, TypeError, KeyError, DataCorruptionError, StandaloneSourceUnproven):
        return False
    return consumed_at is not None and consumed_at < before


def _publish(
    paths: GatewayPaths, batch: list[_Group], result: dict, *, now: float, period: str, max_bytes: int,
    unlink_guard: Callable[[float | None], AbstractContextManager[bool]] | None,
) -> None:
    bucket = cold_segment_bucket(period, now)
    archive = paths.root / "archive"
    try:
        with (_segment_index(paths, write=True) as db, ExitStack() as permission,
              locked_json_path(archive / "terminal-segment-scan", blocking=False),
              locked_json_path(archive / bucket, blocking=False)):
            if _legacy_unlink_permission((), unlink_guard, permission):
                _publish_locked(paths, db, bucket, batch, result, now=now, max_bytes=max_bytes)
    except (OSError, ValueError, sqlite3.Error, DataCorruptionError) as exc:
        # 库里的行都还在，下一轮从头再来。
        result["errors"].append({"path": bucket, "reason": type(exc).__name__})


def _publish_locked(paths: GatewayPaths, db, bucket: str, batch: list[_Group], result: dict, *, now: float,
                    max_bytes: int) -> None:
    ready = [(group, frames) for group in batch
             if (frames := _new_frames(paths, db, group, result, now, max_bytes)) is not None]
    blob = b"".join(frame[-1] for _, frames in ready for frame in frames)
    segment, offset = "", 0
    if blob:
        tail = db.execute("SELECT segment,size FROM gw_seg_tails WHERE bucket=?", (bucket,)).fetchone()
        segment, offset = _append(paths, bucket, tail, blob, max_bytes)
        with os.fdopen(open_readonly_file_beneath(paths.root, (*_SEGMENTS, segment)), "rb") as source:
            source.seek(offset)
            if source.read(len(blob)) != blob:
                raise DataCorruptionError("gateway_terminal_segment_readback_invalid")
        if offset == 0:  # 新开的段：段文件夹可能也是刚建的，它在上两层里的名字先落盘，再删库里的行
            sync_directory(paths.root, ("archive",))
            sync_directory(paths.root, ())
    published, packed, unlinked = [], 0, 0
    with db:
        for group, frames in ready:
            current = (kept_files.revisions(paths.root, _items(group.request_id)) == group.expected
                       and _nothing_left_to_do(db, group.request_id))
            for directory, name, relative, digest, frame in frames:
                if current:
                    db.execute("INSERT INTO gw_seg_files VALUES(?,?,?,?,?,?,?,?,0)",
                               (directory, name, segment, offset, len(frame), digest, relative, now))
                    published.append(offset)
                offset += len(frame)
            if not current:
                result["skipped"] += 1  # 写段的这一会儿里有人改过它，下一轮再归档
                continue
            packed += len(frames)
            unlinked += len(kept_files.delete_batch_cas(
                paths.root, [(*item, row[2]) for item, row in group.rows.items()],
            ))
        if blob:
            db.execute("INSERT OR REPLACE INTO gw_seg_tails VALUES(?,?,?)", (bucket, segment, offset))
    result["packed"] += packed
    result["unlinked"] += unlinked
    if published:
        _confirm(paths, segment, published)


# 函数用途: 恢复线程有没有在这一会儿里把这次请求重新标成“没办完”或“已隔离”；标记变了，记录的版本不变。
def _nothing_left_to_do(db, request_id: str) -> bool:
    return db.execute("SELECT 1 FROM kept_files WHERE family = 'gateway_request_terminal' AND key = ? AND pending != 0",
                      (f"{request_id}.json",)).fetchone() is None


def _new_frames(paths: GatewayPaths, db, group: _Group, result: dict, now: float,
                max_bytes: int) -> list[tuple] | None:
    """这一组还没进过归档的记录；归档里已有同一条、却读不回同样的内容时返回 None，库里这一组留着不动。"""
    directories = {family: directory for family, directory, _ in _GROUP}
    frames = []
    for (family, name), (raw, mtime_ns, _) in group.rows.items():
        directory = directories[family]
        stored = db.execute(_ROW, (directory, name)).fetchone()
        try:
            if stored is not None:
                _confirm_archived(paths, stored, family, f"{directory}/{name}", raw)
                continue
            _, relative, digest, _, frame = _frame(directory, name, raw, mtime_ns, False, now, max_bytes)
        except (OSError, ValueError, DataCorruptionError) as exc:
            result["errors"].append({"path": f"{directory}/{name}", "reason": str(exc)[:240]})
            return None
        frames.append((directory, name, relative, digest, frame))
    return frames


# LLM: 老进程可能停在“已登记进归档”和“清掉原处那份”之间，留在原处的回执会多一个注记、时间也可能是重试的那一次。同一次结算
#   以归档里那份为准，口径与 _pack_input_locked 相同；不然升级后这一组每小时都对不上，永远归不了档。
# 函数用途: 核对归档里已有的就是库里这一条，不是就报错，由调用方把这一组留着不动。
def _confirm_archived(paths: GatewayPaths, stored, family: str, relative: str, raw: bytes) -> None:
    if family == "gateway_input_receipt" and _matching_consumed_input_payload(
            json.loads(raw), _read_row(paths, stored, relative)) is not None:
        return
    _read_row(paths, stored, relative, expected_raw=raw)


def _items(request_id: str) -> list[tuple[str, str]]:
    return [*((family, request_id + suffix) for family, _, suffix in _GROUP),
            *((family, f"{request_id}.json") for family in _QUEUES)]


def _confirm(paths: GatewayPaths, segment: str, offsets: list[int]) -> None:
    """把已经登记的几帧标成已提交；登记表丢了的时候，只有标过的才会被重新登记。"""
    parent = open_directory_beneath(paths.root, _SEGMENTS, require_dir_fd=True)
    try:
        descriptor = os.open(segment, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            for offset in offsets:
                os.pwrite(descriptor, b"1", offset + len(_COMMIT_PREFIX))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        os.close(parent)
