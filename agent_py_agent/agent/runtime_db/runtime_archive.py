# LLM: B2 rtdb（Astra-2 A02）：tool_operations 的无损冷档是清单域 runtime 的一步。只读打开 runtime.db，沿 rowid 把
#   已不再变化的行（终态、已结算、非待人工核对）原样（13 列，outcome_json 一字不改）连同外置正文写进按期间封存的 JSONL
#   段；清单由主控单写，这里只返回新段、续点与域状态。仍可能变化的行（UNKNOWN、执行中、效果未知的失败）不进冷档：
#   续点越过它，行号记进域状态的待补封存表（B2-RUNTIME-02），之后每片先复查这张表，结算了的补封存后移出。“续点之下、
#   且不在待补表里”即已封存，热行删除只认这一口径。待补表以 retention_scan_slice_entries 封顶，满了就停在下一条
#   未定行之前；主控还没回传过域状态时上限为 0，与只认续点的旧口径一致。源换了物理代（文件身份变了）就从 0 重开；
#   表尾的追加在上一快照封存完后由下一片延长快照末端补上。
# 模块用途: 在预算内推进 runtime.db tool_operations 的无损冷档，并给出清单发布后的已封存续点与有界页回收事实。

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import re
import stat
import threading
import time
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from collections.abc import Callable
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ..common.nofollow_fs import (
    NoFollowPathError,
    open_readonly_file_beneath,
    read_bytes_beneath,
    write_bytes_atomic_beneath,
)
from ..contracts.storage_lane_budget import cold_segment_bucket
from ..settings.defaults import default_config_int
from .operations import OP_CANCELLED, OP_FAILED, OP_SUCCEEDED
from .schema import runtime_db_identity, runtime_db_path
from .tool_result_blobs import (
    ToolResultBodyCorrupt,
    archive_result_reads,
    read_tool_result_body,
    tool_result_body_present,
)

# 清单（主控单写）与冷档段目录，均相对 owner 根；段目录下一级是 YYYY-MM。
_MANIFEST_PARTS = ("data", "storage-migration", "manifest.json")
_ARCHIVE_PARTS = ("data", "runtime", "archive")
# 主控清单的结构版本（与 storage_migration.MANIFEST_SCHEMA 一致）；版本不符一律按“无已校验覆盖”处理。
_MANIFEST_SCHEMA = "storage_migration.v1"
_COLUMNS = ("operation_id", "agent_run_id", "attempt_id", "attempt_generation", "tool_operation_generation",
            "operation_type", "canonical_scope", "status", "handler_started_at", "settled_at", "outcome_json",
            "created_at", "updated_at")
# 域状态（主控原样保存在 domains.runtime.domain_state）里“续点之下尚未封存”的行号表键名。
_PENDING_KEY = "pending_rowids"
# 域状态里“已封存但当时外置正文文件缺席（missing:true），待正文恢复后补封”的 rowid -> ref 映射键名。
_MISSING_BLOBS_KEY = "missing_blobs"
# B2 wave 2：旧 NONE 库空闲重建（legacy_rebuild）换名后的连续性记录（owner 根下）：新物理代沿用旧代的封存覆盖。
#   只在换名前已核对两边 (rowid, operation_id) 集合摘要一致时写出；旧版本不读取它。
_CONTINUITY_NAME = "runtime.db.archive-continuity.json"
_DATE_PART = re.compile(r"\d{4}-\d\d(?:-\d\d)?")
_HEX64 = re.compile(r"[0-9a-f]{64}")
# 单个归档核验错误摘要里最多附带的样本操作 ID 个数。
_ARCHIVE_ERROR_SAMPLE_COUNT = 5

# 不可变已核验段与分片续验进度的进程内有界缓存（按文件身份复核，避免同批/跨批重复全文件读算 SHA-256）。
_SEGMENT_CACHE_LOCK = threading.Lock()
_SEGMENT_PROOF_CACHE: OrderedDict[tuple[str, str, str, int, int], _VerifiedSegment] = OrderedDict()
_PARTIAL_SEGMENT_CACHE: OrderedDict[tuple[str, str, str, int, int], _PartialSegmentState] = OrderedDict()
_SEGMENT_CACHE_STATE = {"members": 0}


@dataclass(frozen=True)
class _VerifiedSegment:
    """已核验不可变冷段的成员、完整正文引用与磁盘身份证据。"""

    relative_path: str
    file_identity: tuple[int, int, int, int]
    sha256: str
    bytes: int
    rows: int
    members: dict[int, str]
    verified_blobs: dict[int, str]
    incomplete_bodies: dict[int, tuple[str, str]]


@dataclass
class _PartialSegmentState:
    """跨切片续验大段时保存的增量哈希与已解析行进度。"""

    relative_path: str
    file_identity: tuple[int, int, int, int]
    sha256: str
    bytes: int
    rows: int
    slice_state: dict
    members: dict[int, str]
    verified_blobs: dict[int, str]
    incomplete_bodies: dict[int, tuple[str, str]]


@dataclass(frozen=True)
class RuntimeArchivePolicyView:
    """运行域归档清单与冷保留校验所需的只读视图。"""

    owner_root: Path
    generation: str
    manifest_identity: tuple[int, int, int, int] | None
    highwater: int
    unarchived: frozenset[int]
    segments: tuple[dict, ...]
    retired_ranges: tuple[tuple[int, int], ...]
    retired_legacy_highwater: int
    manifest_error: dict | None = None


@dataclass
class RuntimeArchiveBatchGuard:
    """单批热行删除的写前冷段校验结论与提交前复核器。"""

    owner_root: Path
    view: RuntimeArchivePolicyView
    row_verdicts: dict[int, tuple[str, str, tuple | None]]
    errors_by_key: dict[tuple[str, str], dict]
    budget_stop_index: int | None = None

    # 函数用途: 在 SQLite 写事务提交前复核代际、清单与相关在役段文件身份（只做微秒级 lstat，不读段正文）。
    def confirm_row(self, rowid: int, operation_id: str, settled_at: float, *,
                    audit_cutoff: float | None, precommit_state: dict,
                    read_only_shadow: bool = False) -> tuple[bool, str, dict | None]:
        if not read_only_shadow:
            manifest_ok, manifest_err = _confirm_manifest_and_generation(self.owner_root, self.view, precommit_state)
            if not manifest_ok:
                return False, "archive_manifest_changed", manifest_err
        verdict = self.row_verdicts.get(rowid)
        if verdict is None:
            cold_required = audit_cutoff is None or settled_at >= audit_cutoff
            if cold_required or _matching_segments(self.view.segments, rowid):
                return False, "archive_unverified", None
            return True, "", None
        status, reason, payload = verdict
        if status == "retired":
            return True, "", None
        if status != "verified" or payload is None:
            return False, reason, payload
        relative_path, expected_identity, verified_op = payload
        if verified_op != operation_id:
            err = _archive_error(
                "STORAGE_MIGRATION_SEGMENT_MISMATCH", relative_path, "operation_identity_mismatch",
                f"archive segment {relative_path} rowid {rowid} holds {verified_op}, not {operation_id}",
                first_offset=rowid, end_offset=rowid, operation_ids=(operation_id,),
            )
            return False, "archive_operation_missing", err
        if not read_only_shadow:
            seg_ok, seg_err = _confirm_segment_identity(
                self.owner_root, relative_path, expected_identity, precommit_state, rowid=rowid, operation_id=operation_id)
            if not seg_ok:
                return False, seg_err.get("reason", "archive_segment_missing"), seg_err
        return True, "", None


# 函数用途: 返回 runtime.db 当前物理代的身份串；库不存在时是固定的“缺席”代。
def runtime_archive_generation(owner_root: Path) -> str:
    identity = runtime_db_identity(runtime_db_path(owner_root))
    return "runtime.db:absent" if identity is None else f"runtime.db:{identity[0]}:{identity[1]}"


# 函数用途: 读取重建连续性记录；不存在、读不出或结构不符时返回 None。
def _continuity_record(owner_root: Path) -> dict | None:
    try:
        raw = read_bytes_beneath(Path(owner_root), (_CONTINUITY_NAME,))
        record = json.loads(raw) if raw is not None else None
    except (OSError, ValueError):
        return None
    if (not isinstance(record, dict) or not isinstance(record.get("previous"), str)
            or not isinstance(record.get("current"), str) or not record["previous"] or not record["current"]):
        return None
    return record


# LLM: 只有“清单记的代 == 记录里的旧代，且当前物理代 == 记录里的新代”才算同一行号空间；其他任何组合（再次换库、
#   抢救换库、记录残留）都按换代处理，覆盖归零、从 0 重新封存。
# 函数用途: 判断当前物理代是否经核验的重建延续了清单里记的旧代。
def runtime_archive_continues(owner_root: Path, previous: object, current: str) -> bool:
    if not isinstance(previous, str) or not previous or previous == current:
        return False
    record = _continuity_record(owner_root)
    return record is not None and record["previous"] == previous and record["current"] == current


# LLM: 换名之前落盘（同目录临时文件、fsync、改名、fsync 目录）；记录绑定副本的 inode，副本换名后即是新物理代。
# 函数用途: 写出重建连续性记录。
def write_runtime_archive_continuity(owner_root: Path, *, previous: str, current: str, rows: int, digest: int,
                                     now: float) -> None:
    payload = {"previous": previous, "current": current, "tool_operations_rows": rows,
               "rowid_digest": str(digest), "recorded_at": now}
    write_bytes_atomic_beneath(Path(owner_root), (_CONTINUITY_NAME,),
                               json.dumps(payload, sort_keys=True).encode("utf-8"))


# LLM: 记录指向的新代不是当前物理库（重建在换名前中断、或库后来又被换掉）即是残留；先删记录，再删副本，副本 inode 不会被复用到记录之后。
# 函数用途: 删除已失效的重建连续性记录。
def clear_stale_runtime_archive_continuity(owner_root: Path) -> None:
    record = _continuity_record(owner_root)
    path = Path(owner_root) / _CONTINUITY_NAME
    if (record is None and not path.is_file()) or (record is not None
                                                      and record["current"] == runtime_archive_generation(owner_root)):
        return
    path.unlink(missing_ok=True)


# LLM: 与 history_retention 的 _PENDING_VERIFICATION_SQL 同一口径；只有不会再被改写的行才进冷档，否则冷热两份会不一致。
# 函数用途: 判断一行是否已终态结算且不再变化。
def _immutable(status, settled_at, outcome) -> bool:
    if status not in (OP_SUCCEEDED, OP_FAILED, OP_CANCELLED) or not (isinstance(settled_at, (int, float))
                                                                      and settled_at > 0):
        return False
    if status != OP_FAILED:
        return True
    try:
        result = json.loads(outcome).get("result")
    except (TypeError, ValueError, AttributeError, RecursionError):
        return True
    return not (isinstance(result, dict) and result.get("effect_outcome") == "unknown")


# 函数用途: 按创建时间选择 UTC 期间目录；旧直接入口保留月目录。
def _period(created_at, cold_segment_period: str | None) -> str:
    try:
        stamp = float(created_at)
        if math.isfinite(stamp) and stamp >= 0:
            if cold_segment_period is None:
                return datetime.fromtimestamp(stamp, UTC).strftime("%Y-%m")
            day = cold_segment_bucket(cold_segment_period, stamp).split("-", 1)[1]
            return f"{cold_segment_period}/{day}"
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    if cold_segment_period is None:
        return "1970-01"
    day = cold_segment_bucket(cold_segment_period, 0).split("-", 1)[1]
    return f"{cold_segment_period}/{day}"


# 类用途: 引用的外置正文此刻读不出或校验不符（未了结的封存义务），本片停在该行之前。
class _BodyUnavailable(Exception):
    pass


# LLM: Astra-1 B2-RUNTIME-01：读失败（EIO、链接被拒等）或摘要不符不能记成“缺失”——否则续点越过该行，之后热行删除、
#   blob 回收会毁掉唯一的完整正文。这两种情况抛出 _BodyUnavailable，由调用方停片报错、保留原行与引用、下片重试；
#   只有文件确实不存在（ENOENT，正文早已丢失，再等也回不来）才如实记 missing，封存不会让任何现存内容变少。
# 函数用途: 判断一个 sha256 外置正文文件此刻是否在盘且为普通文件（只做一次 lstat，不读内容）。
def _blob_file_exists(owner_root: Path, ref: object) -> bool:
    digest = ref[7:] if isinstance(ref, str) and ref.startswith("sha256:") else ""
    if not _HEX64.fullmatch(digest):
        return False
    return tool_result_body_present(Path(owner_root), digest)


# 函数用途: 判断待补封外置正文集合里是否已有至少一个正文文件恢复到磁盘。
def has_restorable_missing_blobs(owner_root: Path, missing_blobs: object) -> bool:
    if not isinstance(missing_blobs, dict):
        return False
    return any(_blob_file_exists(owner_root, ref) for ref in missing_blobs.values())


# 函数用途: 读取并按摘要校验一份外置正文，返回 (冷档正文记录, 是否缺文件记 missing)。
def _blob_record_with_status(owner_root: Path, ref: str) -> tuple[dict, bool]:
    digest = ref[7:] if isinstance(ref, str) and ref.startswith("sha256:") else ""
    if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
        raise _BodyUnavailable("invalid_reference")
    try:
        data = read_tool_result_body(owner_root, digest)
    except FileNotFoundError:
        data = None
    except ToolResultBodyCorrupt as exc:
        raise _BodyUnavailable(f"digest_mismatch:{exc}") from exc
    except OSError as exc:
        raise _BodyUnavailable(f"unreadable:{type(exc).__name__}:{exc.errno}") from exc
    if data is None:
        return {"ref": ref, "missing": True}, True
    try:
        return {"ref": ref, "text": data.decode("utf-8")}, False
    except UnicodeDecodeError:
        return {"ref": ref, "base64": base64.b64encode(data).decode("ascii")}, False


def _prepare_segments(generation: str, groups: dict[str, list[tuple[int, bytes]]]) -> list:
    """准备同期间段字节。内容摘要让完整正文补封与先前的缺正文段各有独立路径。"""
    tag = hashlib.sha256(generation.encode("utf-8")).hexdigest()[:12]
    segments = []
    for period, lines in sorted(groups.items()):
        lines.sort()
        first, end = lines[0][0], lines[-1][0]
        data = b"".join(line for _, line in lines)
        digest = hashlib.sha256(data).hexdigest()
        parts = (*_ARCHIVE_PARTS, *period.split("/"), f"tool_operations-{tag}-{first}-{end}-{digest}.jsonl")
        segment = {"relative_path": "/".join(parts), "sha256": digest, "bytes": len(data),
                   "rows": len(lines), "period": parts[-2], "first_offset": first, "end_offset": end}
        segments.append((segment, data))
    return segments


# 函数用途: 取域状态里续点之下尚未封存的行号（升序去重）；结构不符时返回 None。
def _pending_rowids(domain_state: object) -> list[int] | None:
    rowids = domain_state.get(_PENDING_KEY) if isinstance(domain_state, dict) else None
    if not isinstance(rowids, list) or any(type(rowid) is not int or rowid <= 0 for rowid in rowids):
        return None
    return sorted(set(rowids))


def _pending_archive_rows(conn, select, pending, entries):
    # 旧续点可能大于本片上限。按升序主键分组点查，只保留当前正文，缺行也占原待补表的一个位置。
    query = f"{select} WHERE t.rowid IN (SELECT value FROM json_each(?)) ORDER BY t.rowid"
    size = max(1, entries)
    for offset in range(0, len(pending), size):
        page = pending[offset:offset + size]
        with closing(conn.execute(query, (json.dumps(page),))) as rows:
            row = rows.fetchone()
            for rowid in page:
                if row is None or row[0] != rowid:
                    yield None
                else:
                    yield row
                    row = rows.fetchone()


# 函数用途: 解析域状态里待补封的外置正文映射 (rowid -> blob_ref)；结构不符时返回 None。
def _missing_blobs_map(domain_state: object) -> dict[int, str] | None:
    if not isinstance(domain_state, dict):
        return None
    raw = domain_state.get(_MISSING_BLOBS_KEY)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        return None
    parsed: dict[int, str] = {}
    for raw_rowid, ref in raw.items():
        try:
            rowid = int(raw_rowid)
        except (TypeError, ValueError):
            return None
        if rowid <= 0 or not isinstance(ref, str) or not ref.startswith("sha256:"):
            return None
        parsed[rowid] = ref
    return parsed


# 函数用途: 把一行 tool_operations（含外置正文）编成冷档 JSONL 行，返回 (期间目录, 字节, 是否外置正文缺文件)。
def _archive_line(owner_root: Path, rowid: int, payload: dict, ref,
                  cold_segment_period: str | None) -> tuple[str, bytes, bool]:
    line = {"payload": payload, "source_offset": rowid}
    is_missing = False
    if ref:
        line["result_blob"], is_missing = _blob_record_with_status(owner_root, ref)
    return _period(payload["created_at"], cold_segment_period), (json.dumps(line, ensure_ascii=False, separators=(",", ":"))
                                             + "\n").encode("utf-8"), is_missing


# LLM: 读事务只拿快照、不占写锁；每批之间看 should_yield 与 deadline，条数与字节两项预算封顶。外置正文随行写入同一行的
#   result_blob 字段（payload 仍是原样 13 列），以便热行删除、blob 回收之后冷档仍自足。先复查待补封存表再沿续点推进，
#   并在恢复后为先前缺文件的记录安全补封完整正文；待补行与续点推进各自只封存一次，段内按行号排序。
# 函数用途: 在预算内推进本域旧数据的无损封存一片（可续跑、可让步）。
def prepare_runtime_archive_slice(owner_root: Path, *, state: dict, max_rows: int, max_bytes: int,
                                  deadline: float, should_yield: Callable[[], bool]) -> dict:
    from .repository import RuntimeRepository

    cold_segment_period = state.get("cold_segment_period")
    cold_segment_max_bytes = state.get("cold_segment_max_bytes", 0)
    if cold_segment_period not in (None, "day", "week"):
        raise ValueError("cold_segment_period 必须为 day 或 week")
    owner_root = Path(owner_root)
    generation = runtime_archive_generation(owner_root)
    # B2 wave 2：旧库空闲重建换名后，经核验的连续性记录让新物理代接着旧代的续点与待补表，不重封已封存的行。
    same = bool(generation) and (state.get("source_generation") == generation
                                 or runtime_archive_continues(owner_root, state.get("source_generation"), generation))
    highwater = int(state.get("source_highwater") or 0) if same else 0
    snapshot_end = int(state.get("snapshot_end") or 0) if same else 0
    raw_state = state.get("domain_state")
    receipt = {"source_generation": generation, "snapshot_end": snapshot_end, "source_highwater": highwater,
               "new_segments": [], "rows": 0, "bytes": 0, "yielded": False, "complete": True, "error": None}
    pending = _pending_rowids(raw_state) if same and raw_state is not None else []
    missing_blobs = _missing_blobs_map(raw_state) if same and raw_state is not None else {}
    if pending is None or missing_blobs is None:
        receipt["error"] = {"code": "RUNTIME_ARCHIVE_STATE_INVALID",
                            "message": f"domain_state.{_PENDING_KEY} or {_MISSING_BLOBS_KEY} is invalid"}
        return receipt
    init_state: dict = {_PENDING_KEY: pending.copy()}
    if missing_blobs:
        init_state[_MISSING_BLOBS_KEY] = {str(rid): ref for rid, ref in sorted(missing_blobs.items())}
    receipt["domain_state"] = init_state
    if not runtime_db_path(owner_root).is_file():
        return receipt
    entries = default_config_int("retention_scan_slice_entries")
    cap = entries if isinstance(raw_state, dict) else 0
    repo = RuntimeRepository(runtime_db_path(owner_root), read_only=True)
    groups: dict[str, list[tuple[int, bytes]]] = {}
    backfill_groups: dict[str, list[tuple[int, bytes]]] = {}

    def stop_requested() -> bool:
        if should_yield():
            receipt["yielded"] = True
        return receipt["yielded"] or time.monotonic() >= deadline

    # 函数用途: 把一行编进本片分组并计入预算；正文不可用时返回 False（本片尚无进展则记错误），调用方停在该行之前。
    def take(rowid: int, payload: dict, ref, *, backfill: bool = False) -> bool:
        try:
            period, encoded, is_missing = _archive_line(owner_root, rowid, payload, ref, cold_segment_period)
        except _BodyUnavailable as exc:
            if not receipt["rows"]:
                receipt["error"] = {"code": "RUNTIME_ARCHIVE_RESULT_BODY_UNAVAILABLE", "message": (
                    f"operation {payload['operation_id']} result body {ref} not archived: {exc}")}
            return False
        if (cold_segment_max_bytes and receipt["rows"]
                and receipt["bytes"] + len(encoded) > cold_segment_max_bytes):
            # 唯一不可拆的超长行可独立封存；不得与其它行合并越过片限。
            return False
        if backfill:
            if is_missing:
                if ref:
                    missing_blobs[rowid] = ref
                return True
            backfill_groups.setdefault(period, []).append((rowid, encoded))
            missing_blobs.pop(rowid, None)
        else:
            groups.setdefault(period, []).append((rowid, encoded))
            if is_missing and ref:
                missing_blobs[rowid] = ref
            else:
                missing_blobs.pop(rowid, None)
        receipt["rows"] += 1
        receipt["bytes"] += len(encoded)
        return True

    with repo._runtime_connection() as conn, archive_result_reads(owner_root):
        blobs_present = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                     "AND name='tool_operation_result_blobs'").fetchone() is not None
        if highwater >= snapshot_end:
            # 上一快照已封存完：把快照末端延长到当前表尾，补上其后的追加。
            snapshot_end = max(highwater, int(conn.execute("SELECT coalesce(max(rowid),0) FROM tool_operations"
                                                           ).fetchone()[0]))
        blob_join = ("LEFT JOIN tool_operation_result_blobs b ON b.operation_id=t.operation_id" if blobs_present
                     else "LEFT JOIN (SELECT NULL AS operation_id, NULL AS blob_ref) b ON 0")
        select = (f"SELECT t.rowid,{','.join('t.' + column for column in _COLUMNS)},b.blob_ref FROM tool_operations t "
                  f"{blob_join}")
        stop = stop_requested()
        if pending and not stop:
            # 先复查待补表：已结算的补封存并移出；行已不在热库的没有可封存的内容，同样移出；其余原样保留。
            kept = []
            with closing(_pending_archive_rows(conn, select, pending, entries)) as rows:
                for index, rowid in enumerate(pending):
                    if stop or stop_requested():
                        kept.extend(pending[index:])
                        stop = True
                        break
                    row = next(rows)
                    if row is None:
                        continue
                    payload = dict(zip(_COLUMNS, row[1:-1], strict=True))
                    if not _immutable(payload["status"], payload["settled_at"], payload["outcome_json"]):
                        kept.append(rowid)
                    elif not take(rowid, payload, row[-1]):
                        kept.append(rowid)
                        stop = True
                    else:
                        stop = receipt["rows"] >= max_rows or receipt["bytes"] >= max_bytes
            pending = kept
        query = f"{select} WHERE t.rowid>? AND t.rowid<=? ORDER BY t.rowid LIMIT ?"
        batch = max(1, min(max_rows, entries))
        while not stop and highwater < snapshot_end and receipt["rows"] < max_rows and receipt["bytes"] < max_bytes:
            if stop_requested():
                break
            # 一条回执可大于整片字节预算，逐行取数避免为首片预读整批大正文。
            found_row = False
            with closing(conn.execute(query, (highwater, snapshot_end, min(batch, max_rows - receipt["rows"])))) as rows:
                for row in rows:
                    found_row = True
                    if cold_segment_period is not None and time.monotonic() >= deadline:
                        stop = True
                        break
                    rowid, payload = row[0], dict(zip(_COLUMNS, row[1:-1], strict=True))
                    if not _immutable(payload["status"], payload["settled_at"], payload["outcome_json"]):
                        # 仍可能变化：不进冷档，续点越过它并记进待补表；表满了就像以前一样停在它之前。
                        if len(pending) >= cap:
                            stop = True
                            break
                        pending.append(rowid)
                    elif not take(rowid, payload, row[-1]):
                        # 本片已有进展就先交付已封存的行，下一片从这一行开始并如实报错；不写这一行、续点不越过它。
                        stop = True
                        break
                    highwater = rowid
                    if receipt["rows"] >= max_rows or receipt["bytes"] >= max_bytes:
                        break
            if not found_row:
                highwater = snapshot_end
                break
        # 复查先前因 ENOENT 记入 missing_blobs 的行：若正文已恢复在盘且热行仍在，则安全补封完整正文。
        if missing_blobs and not stop and receipt["rows"] < max_rows and receipt["bytes"] < max_bytes:
            ready_rowids = [rid for rid, mref in sorted(missing_blobs.items())
                            if _blob_file_exists(owner_root, mref)]
            if ready_rowids:
                found_missing = {row[0]: row for row in conn.execute(
                    f"{select} WHERE t.rowid IN ({','.join('?' for _ in ready_rowids)})",
                    ready_rowids).fetchall()}
                for rid in ready_rowids:
                    if receipt["rows"] >= max_rows or receipt["bytes"] >= max_bytes:
                        break
                    if stop_requested():
                        stop = True
                        break
                    row = found_missing.get(rid)
                    if row is None:
                        missing_blobs.pop(rid, None)
                        continue
                    payload = dict(zip(_COLUMNS, row[1:-1], strict=True))
                    blob_ref = row[-1]
                    if not blob_ref or not _blob_file_exists(owner_root, blob_ref):
                        if not blob_ref:
                            missing_blobs.pop(rid, None)
                        continue
                    if not take(rid, payload, blob_ref, backfill=True):
                        stop = True
                        break
        # 读快照里的可回收空闲页（只有增量模式的库能回收）：本片若不做页回收，据此回报是否仍待回收；只读两个 PRAGMA。
        reclaimable = (int(conn.execute("PRAGMA auto_vacuum").fetchone()[0]) == 2
                       and int(conn.execute("PRAGMA freelist_count").fetchone()[0]) > 0)
    if groups or backfill_groups:
        receipt["retained_segments"] = [
            *_prepare_segments(generation, groups),
            *_prepare_segments(generation, backfill_groups),
        ]
        # 配额延期时只能回传本片开始时已经发布的覆盖。
        receipt["copy_start"] = {"source_highwater": receipt["source_highwater"], "domain_state": init_state}
    out_state: dict = {_PENDING_KEY: pending}
    if missing_blobs:
        out_state[_MISSING_BLOBS_KEY] = {str(rid): ref for rid, ref in sorted(missing_blobs.items())}
    has_ready_backfill = any(_blob_file_exists(owner_root, mref) for mref in missing_blobs.values())
    receipt.update(snapshot_end=snapshot_end, source_highwater=highwater, domain_state=out_state,
                   complete=highwater >= snapshot_end and not pending and not has_ready_backfill)
    if receipt["error"] is not None:
        return receipt
    # 热行删除只走 runtime_history 通道的删除合同（墓碑、代数高水位、活动 run 与 legal hold 校验），且只删清单已发布
    #   续点之下、不在待补表里的行；这里只做有界页回收，把删除腾出的空闲页还给文件系统。
    # reclaim_pending 如实回报本片之后是否还有空闲页待回收，主控据此不把本域记为追平：让步或到时而没做回收时按读快照里的
    #   可回收空闲页判断；做了回收时按回收前的空闲页是否多于本片释放的页判断。库忙延期的片释放 0 页，同样带回收事实并注明原因。
    receipt["reclaim_pending"] = reclaimable
    if not receipt["yielded"] and time.monotonic() < deadline and not should_yield():
        facts = reclaim_runtime_pages_slice(owner_root)
        receipt["reclaim_pending"] = facts["eligible_freelist_before"] > facts["pages_released"]
        if facts["eligible_freelist_before"] > 0:
            receipt["page_reclaim"] = {key: facts[key] for key in (
                "eligible_freelist_before", "pages_released", "configured_page_limit", "maximum_slice_pages",
                "deferred_reason") if key in facts}
    return receipt


def advance_runtime_archive_slice(owner_root: Path, *, state: dict, max_rows: int, max_bytes: int,
                                  deadline: float, should_yield: Callable[[], bool]) -> dict:
    """独立域调用也走同一准入与结算，直接产出已落盘、可核验的段。"""
    from ..user_space.storage_migration import materialize_retained_segments

    result = prepare_runtime_archive_slice(owner_root, state=state, max_rows=max_rows, max_bytes=max_bytes,
                                           deadline=deadline, should_yield=should_yield)
    with ExitStack() as held:
        return materialize_retained_segments(Path(owner_root), result, held)


# LLM: 清单由主控在校验段之后单写；这里只读。清单不存在表示本 owner 未开启迁移（返回 None，沿用原保留行为）；存在但读不出、
#   代不符、没有整数续点或域状态结构不符一律按 (0, 空) 处理（迁移已开启而本代还没有经过校验的冷档，热行一行也不删）。
#   域状态缺席是旧清单或从未回传域状态的主控：那时续点从不越过未定行，续点之下全部已封存，待补表为空。
# 函数用途: 返回清单里本代 runtime 域已校验封存的范围（续点、续点之下尚未封存的行号）；未开启迁移时为 None。
def runtime_archive_sealed_coverage(owner_root: Path) -> tuple[int, frozenset[int]] | None:
    owner_root = Path(owner_root)
    try:
        raw = read_bytes_beneath(owner_root, _MANIFEST_PARTS)
    except FileNotFoundError:
        return None
    except OSError:
        return 0, frozenset()
    if raw is None:
        return None
    try:
        manifest = json.loads(raw)
    except ValueError:
        return 0, frozenset()
    if (not isinstance(manifest, dict) or manifest.get("schema") != _MANIFEST_SCHEMA
            or not isinstance(manifest.get("domains"), dict)):
        return 0, frozenset()
    domain = manifest["domains"].get("runtime")
    if not isinstance(domain, dict):
        return 0, frozenset()
    highwater = domain.get("source_highwater")
    unsealed = [] if domain.get("domain_state") is None else _pending_rowids(domain["domain_state"])
    generation = runtime_archive_generation(owner_root)
    if ((domain.get("source_generation") != generation
         and not runtime_archive_continues(owner_root, domain.get("source_generation"), generation))
            or type(highwater) is not int or unsealed is None):
        return 0, frozenset()
    return max(0, highwater), frozenset(unsealed)


# 函数用途: 构造一条带有已注册错误码和恢复动作的结构化归档核验错误。
def _archive_error(code: str, path: str, reason: str, message: str, *,
                   first_offset: int | None = None, end_offset: int | None = None,
                   operation_ids: tuple[str, ...] = ()) -> dict:
    from ..contracts.error_taxonomy import error_contract

    contract = error_contract(code)
    entry: dict = {
        "code": contract.code,
        "path": path,
        "reason": reason,
        "message": message[:300],
        "recommended_action": contract.recommended_action,
        "recovery_hint": contract.recovery_hint,
    }
    if first_offset is not None:
        entry["first_offset"] = first_offset
    if end_offset is not None:
        entry["end_offset"] = end_offset
    if operation_ids:
        entry["affected_operation_ids_sample"] = list(operation_ids[:_ARCHIVE_ERROR_SAMPLE_COUNT])
    return entry


# 函数用途: 读取清单路径的文件身份（设备、inode、大小、修改时间）。
def _manifest_lstat(owner_root: Path) -> tuple[int, int, int, int] | None:
    path = Path(owner_root).joinpath(*_MANIFEST_PARTS)
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode):
        raise OSError("manifest is not a regular file")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


# 函数用途: 解析并校验清单中的正式退役摘要，返回 (退役区间元组, 旧格式高水位)。
def _parse_retired_summary(retired: object) -> tuple[tuple[tuple[int, int], ...], int]:
    if not isinstance(retired, dict):
        return (), 0
    segments = retired.get("segments")
    if type(segments) is not int or segments <= 0:
        return (), 0
    raw_ranges = retired.get("ranges")
    if isinstance(raw_ranges, list):
        parsed: list[tuple[int, int]] = []
        for item in raw_ranges:
            if (isinstance(item, (list, tuple)) and len(item) == 2
                    and type(item[0]) is int and type(item[1]) is int and item[0] <= item[1]):
                parsed.append((item[0], item[1]))
        return tuple(parsed), 0
    highwater = retired.get("highwater")
    return (), max(0, highwater) if type(highwater) is int else 0


# 函数用途: 读取当前 owner 的运行时归档视图（含在役段清单与正式退役范围）；未开启迁移时返回 None。
def load_runtime_archive_view(owner_root: Path) -> RuntimeArchivePolicyView | None:
    owner_root = Path(owner_root)
    manifest_rel = "/".join(_MANIFEST_PARTS)
    generation = runtime_archive_generation(owner_root)
    manifest_identity = None

    def empty_view(err: dict | None = None) -> RuntimeArchivePolicyView:
        return RuntimeArchivePolicyView(owner_root, generation, manifest_identity, 0, frozenset(), (), (), 0, err)

    try:
        descriptor = open_readonly_file_beneath(owner_root, _MANIFEST_PARTS)
    except FileNotFoundError:
        return None
    except (NoFollowPathError, OSError) as exc:
        err = _archive_error("STORAGE_MIGRATION_MANIFEST_UNREADABLE", manifest_rel, "manifest_unreadable",
                             f"{type(exc).__name__}: {exc}")
        return empty_view(err)
    try:
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            manifest_identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            raw = handle.read()
    except OSError as exc:
        manifest_identity = None
        err = _archive_error("STORAGE_MIGRATION_MANIFEST_UNREADABLE", manifest_rel, "manifest_unreadable",
                             f"{type(exc).__name__}: {exc}")
        return empty_view(err)
    try:
        manifest = json.loads(raw)
    except ValueError as exc:
        err = _archive_error("STORAGE_MIGRATION_MANIFEST_UNREADABLE", manifest_rel, "manifest_malformed",
                             f"manifest JSON invalid: {exc}")
        return empty_view(err)
    if (not isinstance(manifest, dict) or manifest.get("schema") != _MANIFEST_SCHEMA
            or not isinstance(manifest.get("domains"), dict)):
        err = _archive_error("STORAGE_MIGRATION_MANIFEST_UNREADABLE", manifest_rel, "manifest_schema_invalid",
                             "manifest schema or domains object is invalid")
        return empty_view(err)
    domain = manifest["domains"].get("runtime")
    if domain is None:
        return empty_view()
    if not isinstance(domain, dict):
        err = _archive_error("STORAGE_MIGRATION_MANIFEST_UNREADABLE", manifest_rel, "manifest_domain_invalid",
                             "domains.runtime is not a JSON object")
        return empty_view(err)
    highwater = domain.get("source_highwater")
    unsealed = [] if domain.get("domain_state") is None else _pending_rowids(domain["domain_state"])
    domain_gen = domain.get("source_generation")
    same_gen = domain_gen == generation or runtime_archive_continues(owner_root, domain_gen, generation)
    if not same_gen or type(highwater) is not int or unsealed is None:
        err = None
        if not same_gen and type(highwater) is int and highwater > 0:
            err = _archive_error("STORAGE_MIGRATION_SEGMENT_INVALID", manifest_rel, "generation_mismatch",
                                 "runtime.db generation does not match manifest source_generation")
        elif domain.get("domain_state") is not None and unsealed is None:
            err = _archive_error("STORAGE_MIGRATION_MANIFEST_UNREADABLE", manifest_rel, "domain_state_invalid",
                                 "domains.runtime.domain_state is invalid")
        return empty_view(err)
    raw_segments = domain.get("sealed_segments")
    segments: list[dict] = []
    if isinstance(raw_segments, list):
        for item in raw_segments:
            if not isinstance(item, dict) or not isinstance(item.get("relative_path"), str):
                continue
            seg_gen = item.get("source_generation")
            if seg_gen is not None and seg_gen != generation and not runtime_archive_continues(
                    owner_root, seg_gen, generation):
                continue
            segments.append(item)
    retired_ranges, retired_legacy_hw = _parse_retired_summary(domain.get("retired"))
    return RuntimeArchivePolicyView(
        owner_root=owner_root, generation=generation, manifest_identity=manifest_identity,
        highwater=max(0, highwater), unarchived=frozenset(unsealed), segments=tuple(segments),
        retired_ranges=retired_ranges, retired_legacy_highwater=retired_legacy_hw, manifest_error=None,
    )


# 函数用途: 判断给定 rowid 是否落在清单正式退役摘要内。
def _is_formally_retired(view: RuntimeArchivePolicyView, rowid: int) -> bool:
    if view.retired_ranges:
        return any(lo <= rowid <= hi for lo, hi in view.retired_ranges)
    return view.retired_legacy_highwater > 0 and rowid <= view.retired_legacy_highwater


# 函数用途: 返回在役段清单里可能覆盖给定 rowid 的段（先按偏移范围收窄，无范围字段时按兜底段检查）。
def _matching_segments(segments: tuple[dict, ...], rowid: int) -> tuple[list[dict], list[dict]]:
    bounded: list[dict] = []
    unbounded: list[dict] = []
    for seg in segments:
        first, end = seg.get("first_offset"), seg.get("end_offset")
        if type(first) is int and type(end) is int:
            if first <= rowid <= end:
                bounded.append(seg)
        else:
            unbounded.append(seg)
    return bounded, unbounded


# 函数用途: 判断两个段记录是否存在可复用/合法路径、预期摘要和长度字段。
def _validate_segment_record(segment: dict) -> tuple[str, str, int, int] | dict:
    rel = str(segment.get("relative_path") or "")
    sha = segment.get("sha256")
    size = segment.get("bytes")
    rows = segment.get("rows")
    if (not rel or not isinstance(sha, str) or not _HEX64.fullmatch(sha)
            or type(size) is not int or size < 0 or type(rows) is not int or rows < 0):
        return _archive_error("STORAGE_MIGRATION_SEGMENT_INVALID", rel or "/".join(_MANIFEST_PARTS),
                              "segment_record_invalid", f"segment record {rel!r} has invalid metadata",
                              first_offset=segment.get("first_offset") if type(segment.get("first_offset")) is int else None,
                              end_offset=segment.get("end_offset") if type(segment.get("end_offset")) is int else None)
    relative = Path(rel)
    if relative.is_absolute() or ".." in relative.parts or not any(_DATE_PART.fullmatch(p) for p in relative.parts[:-1]):
        return _archive_error("STORAGE_MIGRATION_SEGMENT_INVALID", rel, "segment_path_invalid",
                              f"segment path {rel} is invalid or lacks a date directory")
    return rel, sha, size, rows


# 函数用途: 快速探测段文件磁盘身份与进程内不可变证据缓存；未命中缓存且需读盘验证时返回 ("needs_read", file_identity)。
def _probe_segment_cache(owner_root: Path, segment: dict) -> tuple[str, object]:
    validated = _validate_segment_record(segment)
    if isinstance(validated, dict):
        return "error", validated
    rel, sha, expected_bytes, expected_rows = validated
    root = Path(owner_root).resolve()
    target = root / rel
    try:
        info = os.lstat(target)
    except FileNotFoundError as exc:
        return "error", _archive_error(
            "STORAGE_MIGRATION_SEGMENT_MISSING", rel, "segment_missing",
            f"sealed archive segment {rel} is missing on disk: {exc}",
            first_offset=segment.get("first_offset") if type(segment.get("first_offset")) is int else None,
            end_offset=segment.get("end_offset") if type(segment.get("end_offset")) is int else None,
        )
    except OSError as exc:
        return "error", _archive_error(
            "STORAGE_MIGRATION_SEGMENT_INVALID", rel, "segment_unreadable",
            f"sealed archive segment {rel} stat failed: {type(exc).__name__}: {exc}",
        )
    if not stat.S_ISREG(info.st_mode) or target.resolve().parent != target.parent.resolve() or not target.resolve().is_relative_to(root):
        return "error", _archive_error(
            "STORAGE_MIGRATION_SEGMENT_INVALID", rel, "segment_path_invalid",
            f"sealed archive segment {rel} is not a regular file inside owner root",
        )
    if info.st_size != expected_bytes:
        reason = "segment_truncated" if info.st_size < expected_bytes else "segment_size_mismatch"
        return "error", _archive_error(
            "STORAGE_MIGRATION_SEGMENT_MISMATCH", rel, reason,
            f"sealed archive segment {rel} size {info.st_size} != expected {expected_bytes}",
            first_offset=segment.get("first_offset") if type(segment.get("first_offset")) is int else None,
            end_offset=segment.get("end_offset") if type(segment.get("end_offset")) is int else None,
        )
    file_identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    cache_key = (str(root), rel, sha, expected_bytes, expected_rows)
    with _SEGMENT_CACHE_LOCK:
        cached = _SEGMENT_PROOF_CACHE.get(cache_key)
        if cached is not None and cached.file_identity == file_identity:
            _SEGMENT_PROOF_CACHE.move_to_end(cache_key)
            return "hit", cached
    return "needs_read", file_identity


# 函数用途: 写入不可变已核验段缓存并按配置规模执行有界 LRU 淘汰。
def _store_verified_segment(root: Path, segment: _VerifiedSegment) -> None:
    max_segments = max(16, default_config_int("background_owner_workers") * 4)
    max_members = max(4096, default_config_int("retention_scan_slice_entries") * 256)
    cache_key = (str(root), segment.relative_path, segment.sha256, segment.bytes, segment.rows)
    with _SEGMENT_CACHE_LOCK:
        _PARTIAL_SEGMENT_CACHE.pop(cache_key, None)
        previous = _SEGMENT_PROOF_CACHE.pop(cache_key, None)
        if previous is not None:
            _SEGMENT_CACHE_STATE["members"] -= len(previous.members)
        _SEGMENT_PROOF_CACHE[cache_key] = segment
        _SEGMENT_CACHE_STATE["members"] += len(segment.members)
        while len(_SEGMENT_PROOF_CACHE) > max_segments or (
                max_members < _SEGMENT_CACHE_STATE["members"] and len(_SEGMENT_PROOF_CACHE) > 1):
            _, evicted = _SEGMENT_PROOF_CACHE.popitem(last=False)
            _SEGMENT_CACHE_STATE["members"] -= len(evicted.members)


# 函数用途: 保存未读完的分片核验进度（按文件身份复核，有界 LRU 淘汰）。
def _store_partial_segment(root: Path, partial: _PartialSegmentState) -> None:
    max_segments = max(16, default_config_int("background_owner_workers") * 4)
    cache_key = (str(root), partial.relative_path, partial.sha256, partial.bytes, partial.rows)
    with _SEGMENT_CACHE_LOCK:
        _PARTIAL_SEGMENT_CACHE[cache_key] = partial
        _PARTIAL_SEGMENT_CACHE.move_to_end(cache_key)
        while len(_PARTIAL_SEGMENT_CACHE) > max_segments:
            _PARTIAL_SEGMENT_CACHE.popitem(last=False)


# 函数用途: 按快速预检从操作结果 JSON 中取出外置正文回执（仅在含 externalized 字样时解析 JSON）。
def _expected_externalized_receipt(payload: dict) -> dict | None:
    raw_outcome = payload.get("outcome_json")
    if not isinstance(raw_outcome, str) or '"externalized"' not in raw_outcome:
        return None
    try:
        outcome = json.loads(raw_outcome)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(outcome, dict):
        return None
    result = outcome.get("result")
    if not isinstance(result, dict):
        return None
    ext = result.get("externalized")
    return ext if isinstance(ext, dict) else None


# 函数用途: 校验冷段单行内与操作绑定的外置正文完整性，区分 missing:true 与可恢复完整正文。
def _verify_segment_line(rel: str, raw_line: bytes, members: dict[int, str],
                         verified_blobs: dict[int, str],
                         incomplete_bodies: dict[int, tuple[str, str]]) -> None:
    from ..user_space.storage_migration import StorageMigrationError

    try:
        record = json.loads(raw_line)
    except (ValueError, TypeError, RecursionError) as exc:
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_INVALID",
                                    f"segment {rel} line JSON invalid: {exc}") from exc
    if not isinstance(record, dict):
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_INVALID", f"segment {rel} line is not an object")
    offset = record.get("source_offset")
    payload = record.get("payload")
    op_id = payload.get("operation_id") if isinstance(payload, dict) else None
    if type(offset) is not int or offset <= 0 or not isinstance(op_id, str) or not op_id:
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_INVALID",
                                    f"segment {rel} line missing valid source_offset or operation_id")
    ext = _expected_externalized_receipt(payload)
    if "result_blob" in record:
        blob = record["result_blob"]
        if (not isinstance(blob, dict) or not isinstance(blob.get("ref"), str)
                or not (isinstance(blob.get("text"), str) or isinstance(blob.get("base64"), str)
                        or blob.get("missing") is True)):
            raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_INVALID",
                                        f"segment {rel} line has unreadable result_blob record")
        blob_ref = blob["ref"]
        digest = blob_ref[7:] if blob_ref.startswith("sha256:") else ""
        ext_ref = ext.get("ref") if ext is not None else None
        if not _HEX64.fullmatch(digest):
            incomplete_bodies[offset] = ("result_body_invalid", blob_ref)
        elif ext_ref is not None and blob_ref != ext_ref:
            incomplete_bodies[offset] = ("result_body_ref_mismatch", str(ext_ref))
        elif blob.get("missing") is True:
            incomplete_bodies[offset] = ("result_body_missing", blob_ref)
        else:
            raw_bytes: bytes | None = None
            if isinstance(blob.get("text"), str):
                raw_bytes = blob["text"].encode("utf-8")
            elif isinstance(blob.get("base64"), str):
                try:
                    raw_bytes = base64.b64decode(blob["base64"], validate=True)
                except (ValueError, binascii.Error):
                    raw_bytes = None
            body_ok = raw_bytes is not None and hashlib.sha256(raw_bytes).hexdigest() == digest
            if body_ok and ext is not None and type(ext.get("bytes")) is int:
                body_ok = len(raw_bytes) == ext["bytes"]
            if (body_ok and isinstance(blob.get("text"), str) and ext is not None
                    and isinstance(ext.get("fields"), list) and ext["fields"]):
                try:
                    parsed_body = json.loads(raw_bytes)
                except (ValueError, UnicodeDecodeError):
                    body_ok = False
                else:
                    body_ok = (isinstance(parsed_body, dict)
                               and sorted(parsed_body) == sorted(str(f) for f in ext["fields"]))
            if body_ok:
                verified_blobs[offset] = blob_ref
            else:
                incomplete_bodies[offset] = ("result_body_corrupt", blob_ref)
    elif ext is not None:
        incomplete_bodies[offset] = ("result_body_missing", str(ext.get("ref") or ""))
    members[offset] = op_id


# 函数用途: 在写锁外按字节与时间预算可续作地核验冷档段成员，返回 (已核验段或 None, 错误或 None, 本次读盘字节, 是否因预算暂停)。
def verify_runtime_segment_slice(owner_root: Path, segment: dict, *, max_bytes: int | None = None,
                                 deadline: float | None = None) -> tuple[_VerifiedSegment | None, dict | None, int, bool]:
    from ..user_space.storage_migration import StorageMigrationError, verify_segment

    probe_status, probe_payload = _probe_segment_cache(owner_root, segment)
    if probe_status == "hit":
        return probe_payload, None, 0, False
    if probe_status == "error":
        return None, probe_payload, 0, False

    if (max_bytes is not None and max_bytes <= 0) or (deadline is not None and time.monotonic() >= deadline):
        return None, None, 0, True

    file_identity = probe_payload
    rel = str(segment["relative_path"])
    sha = str(segment["sha256"])
    expected_bytes = int(segment["bytes"])
    expected_rows = int(segment["rows"])
    root = Path(owner_root).resolve()
    cache_key = (str(root), rel, sha, expected_bytes, expected_rows)
    with _SEGMENT_CACHE_LOCK:
        partial = _PARTIAL_SEGMENT_CACHE.pop(cache_key, None)
    if partial is None or partial.file_identity != file_identity:
        partial = _PartialSegmentState(
            relative_path=rel, file_identity=file_identity, sha256=sha,
            bytes=expected_bytes, rows=expected_rows, slice_state={},
            members={}, verified_blobs={}, incomplete_bodies={},
        )
    prev_offset = int(partial.slice_state.get("offset") or 0)

    def collect_line(raw_line: bytes) -> None:
        _verify_segment_line(rel, raw_line, partial.members, partial.verified_blobs, partial.incomplete_bodies)

    try:
        verified = verify_segment(
            root, segment, on_line=collect_line,
            slice_state=partial.slice_state, max_bytes=max_bytes, deadline=deadline,
        )
    except StorageMigrationError as exc:
        reason = "segment_missing" if exc.code == "STORAGE_MIGRATION_SEGMENT_MISSING" else (
            "segment_digest_mismatch" if exc.code == "STORAGE_MIGRATION_SEGMENT_MISMATCH" else "segment_invalid")
        if "short" in exc.message or "incomplete line" in exc.message:
            reason = "segment_truncated"
        err = _archive_error(
            exc.code, rel, reason, exc.message,
            first_offset=segment.get("first_offset") if type(segment.get("first_offset")) is int else None,
            end_offset=segment.get("end_offset") if type(segment.get("end_offset")) is int else None,
        )
        read_now = max(0, int(partial.slice_state.get("offset") or 0) - prev_offset)
        return None, err, 0 if exc.code == "STORAGE_MIGRATION_SEGMENT_MISSING" else (read_now or expected_bytes), False

    bytes_read = int(verified.get("bytes_read", max(0, int(partial.slice_state.get("offset") or 0) - prev_offset)))
    if not verified.get("complete", True):
        _store_partial_segment(root, partial)
        return None, None, bytes_read, True

    verified_identity = verified["file_identity"]
    try:
        post_info = os.lstat(root / rel)
    except OSError as exc:
        return None, _archive_error("STORAGE_MIGRATION_SEGMENT_MISSING", rel, "segment_missing",
                                    f"segment {rel} disappeared during verification: {exc}"), bytes_read, False
    if (post_info.st_dev, post_info.st_ino, post_info.st_size, post_info.st_mtime_ns) != verified_identity:
        return None, _archive_error("STORAGE_MIGRATION_SEGMENT_MISMATCH", rel, "segment_changed_during_verify",
                                    f"segment {rel} changed during verification"), bytes_read, False

    proof = _VerifiedSegment(
        relative_path=rel, file_identity=verified_identity, sha256=sha,
        bytes=expected_bytes, rows=expected_rows, members=partial.members,
        verified_blobs=partial.verified_blobs, incomplete_bodies=partial.incomplete_bodies,
    )
    _store_verified_segment(root, proof)
    return proof, None, bytes_read, False


# 函数用途: 分片扫描历史已发布冷段中的 missing:true 记录，供迁移编排器发现并补封已恢复的旧段正文。
def scan_legacy_missing_blobs_slice(owner_root: Path, *, scan_state: object, revision: object,
                                    manifest_id: object, max_bytes: int,
                                    deadline: float) -> tuple[dict, dict[str, str]]:
    from .repository import RuntimeRepository

    owner_root = Path(owner_root)
    db_path = runtime_db_path(owner_root)
    done_state = {"rev": revision, "manifest": manifest_id, "done": True}
    if not db_path.is_file():
        return done_state, {}
    repo = RuntimeRepository(db_path, read_only=True)
    with repo._runtime_connection() as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='tool_operation_result_blobs'").fetchone() is None:
            return done_state, {}
        # 先沿引用索引读至多一页和一个续点。只有少数外置结果时，不必逐行试探整段操作。
        page = default_config_int("retention_scan_slice_entries")
        refs = [rid for rid, in conn.execute(
            "SELECT rowid FROM tool_operation_result_blobs WHERE blob_ref GLOB 'sha256:*' LIMIT ?", (page + 1,))]
        if not refs:
            return done_state, {}
        view = load_runtime_archive_view(owner_root)
        if view is None or view.manifest_error is not None or not view.segments:
            return done_state, {}

        # next_idx 在旧版也是有热引用的段序号。两种查询都保留无界旧段和清单顺序。
        bounds = []
        for segment in view.segments:
            first, last = segment.get("first_offset"), segment.get("end_offset")
            bounds.append((first, last) if type(first) is int and type(last) is int else None)
        if len(refs) <= page:
            hot = sorted(rid for rid, in conn.execute(
                "SELECT t.rowid FROM json_each(?) j CROSS JOIN tool_operation_result_blobs b ON b.rowid=j.value "
                "CROSS JOIN tool_operations t ON t.operation_id=b.operation_id WHERE t.rowid>0", (json.dumps(refs),)))
            candidates = [i for i, span in enumerate(bounds)
                          if span is None or bisect_left(hot, span[0]) < bisect_right(hot, span[1])]
        else:
            candidates = [i for i, in conn.execute(
                "SELECT s.key FROM json_each(?) s WHERE s.value IS NULL OR EXISTS ("
                "SELECT 1 FROM tool_operations t CROSS JOIN tool_operation_result_blobs b ON b.operation_id=t.operation_id "
                "WHERE t.rowid BETWEEN max(1,json_extract(s.value,'$[0]')) AND json_extract(s.value,'$[1]') "
                "AND b.blob_ref GLOB 'sha256:*') ORDER BY s.key", (json.dumps(bounds),))]
        # 只统计候选段，避免倒置的空区间从别的段扣掉一次覆盖。无界段覆盖所有正行号。
        starts = sorted(bounds[i][0] if bounds[i] else 1 for i in candidates)
        ends = sorted(bounds[i][1] for i in candidates if bounds[i])
        if (isinstance(scan_state, dict) and scan_state.get("rev") == revision
                and scan_state.get("manifest") == manifest_id and not scan_state.get("done")):
            idx = max(0, int(scan_state.get("next_idx") or 0))
            found = dict(scan_state.get("found") or {})
            verified_full = set(scan_state.get("verified_full") or ())
        else:
            idx = 0
            found = {}
            verified_full = set()
        bytes_used = 0
        incomplete = set()
        full = set()
        while idx < len(candidates):
            rem_bytes = max(0, max_bytes - bytes_used)
            v_seg, _v_err, bytes_read, deferred = verify_runtime_segment_slice(
                owner_root, view.segments[candidates[idx]], max_bytes=rem_bytes, deadline=deadline,
            )
            bytes_used += bytes_read
            if deferred:
                break
            if v_seg is not None:
                incomplete.update(v_seg.incomplete_bodies)
                # 暂存期间恢复的正文会与原缺口并进同一段，仍须比对热引用。
                full.update((rid, ref) for rid, ref in v_seg.verified_blobs.items()
                            if rid in v_seg.incomplete_bodies or bisect_right(starts, rid) - bisect_left(ends, rid) > 1)
            idx += 1
        wanted = incomplete | {rid for rid, _ in full}
        if wanted:
            for rid, ref in conn.execute(
                "SELECT t.rowid,b.blob_ref FROM json_each(?) j CROSS JOIN tool_operations t ON t.rowid=j.value "
                "CROSS JOIN tool_operation_result_blobs b ON b.operation_id=t.operation_id WHERE b.blob_ref GLOB 'sha256:*'",
                (json.dumps(list(wanted)),),
            ):
                if rid in incomplete:
                    found[str(rid)] = ref
                if (rid, ref) in full:
                    verified_full.add(rid)
    if idx < len(candidates):
        done_state = {
            "rev": revision, "manifest": manifest_id, "done": False,
            "next_idx": idx, "found": found, "verified_full": sorted(verified_full),
        }
    final_found = {k: v for k, v in found.items() if int(k) not in verified_full}
    return done_state, final_found


# 函数用途: 累计单段故障的影响行数、偏移边界与样本操作 ID。
def _record_segment_error(errors_by_key: dict[tuple[str, str], dict], err: dict,
                          rowid: int, operation_id: str) -> None:
    key = (err["code"], err["path"])
    existing = errors_by_key.get(key)
    if existing is None:
        entry = {**err, "affected_rows": 1}
        entry.setdefault("first_offset", rowid)
        entry.setdefault("end_offset", rowid)
        entry["affected_operation_ids_sample"] = [operation_id]
        errors_by_key[key] = entry
        return
    existing["affected_rows"] += 1
    existing["first_offset"] = min(existing.get("first_offset", rowid), rowid)
    existing["end_offset"] = max(existing.get("end_offset", rowid), rowid)
    sample = existing.setdefault("affected_operation_ids_sample", [])
    if operation_id not in sample and len(sample) < _ARCHIVE_ERROR_SAMPLE_COUNT:
        sample.append(operation_id)


# 函数用途: 在写锁外按本批候选和可用预算核验涉及的冷段，返回写事务复核器。
def prepare_runtime_archive_batch(
    owner_root: Path,
    view: RuntimeArchivePolicyView,
    candidates: list[tuple[int, str, float]],
    *,
    audit_cutoff: float | None,
    max_bytes: int | None = None,
    deadline: float | None = None,
    verified_cache: dict[str, tuple[_VerifiedSegment | None, dict | None]] | None = None,
    budget_state: dict | None = None,
    expected_blob_refs: dict[int, str] | None = None,
) -> RuntimeArchiveBatchGuard:
    owner_root = Path(owner_root)
    local_cache = verified_cache if verified_cache is not None else {}
    budget = budget_state if budget_state is not None else {"bytes": 0}
    row_verdicts: dict[int, tuple[str, str, tuple | None]] = {}
    errors_by_key: dict[tuple[str, str], dict] = {}
    budget_stop_index: int | None = None

    def check_segment(seg: dict) -> tuple[_VerifiedSegment | None, dict | None, bool]:
        rel = str(seg.get("relative_path") or "")
        if rel in local_cache:
            cached_seg, cached_err = local_cache[rel]
            return cached_seg, cached_err, False
        rem_bytes = None if max_bytes is None else max(0, max_bytes - budget["bytes"])
        v_seg, v_err, bytes_read, deferred = verify_runtime_segment_slice(
            owner_root, seg, max_bytes=rem_bytes, deadline=deadline,
        )
        budget["bytes"] += bytes_read
        if deferred:
            return None, None, True
        local_cache[rel] = (v_seg, v_err)
        return v_seg, v_err, False

    for index, (rowid, operation_id, settled_at) in enumerate(candidates):
        if view.manifest_error is not None:
            row_verdicts[rowid] = ("keep", "archive_manifest_unreadable", view.manifest_error)
            _record_segment_error(errors_by_key, view.manifest_error, rowid, operation_id)
            continue
        bounded, unbounded = _matching_segments(view.segments, rowid)
        cold_required = audit_cutoff is None or settled_at >= audit_cutoff
        formally_retired = _is_formally_retired(view, rowid)
        if not bounded and not unbounded:
            if not cold_required or formally_retired:
                row_verdicts[rowid] = ("retired", "", None)
            else:
                err = _archive_error(
                    "STORAGE_MIGRATION_SEGMENT_MISSING", "/".join(_MANIFEST_PARTS), "segment_coverage_missing",
                    f"no sealed archive segment covers operation {operation_id} (rowid {rowid}) within cold retention",
                    first_offset=rowid, end_offset=rowid, operation_ids=(operation_id,),
                )
                row_verdicts[rowid] = ("keep", "archive_segment_missing", err)
                _record_segment_error(errors_by_key, err, rowid, operation_id)
            continue

        verified_proof = None
        last_error = None
        body_incomplete_err = None
        hit_budget = False
        expected_ref = expected_blob_refs.get(rowid) if expected_blob_refs is not None else None
        for group in (bounded, unbounded):
            for seg in group:
                v_seg, v_err, deferred = check_segment(seg)
                if deferred:
                    hit_budget = True
                    break
                if v_seg is not None and v_seg.members.get(rowid) == operation_id:
                    incomplete = v_seg.incomplete_bodies.get(rowid)
                    if incomplete is not None:
                        reason_code, missing_ref = incomplete
                        if body_incomplete_err is None:
                            code = ("STORAGE_MIGRATION_SEGMENT_MISSING"
                                    if reason_code == "result_body_missing"
                                    else "STORAGE_MIGRATION_SEGMENT_MISMATCH")
                            body_incomplete_err = _archive_error(
                                code, v_seg.relative_path, reason_code,
                                f"archive segment {v_seg.relative_path} lacks verifiable full body "
                                f"for {operation_id} ({missing_ref})",
                                first_offset=rowid, end_offset=rowid, operation_ids=(operation_id,),
                            )
                        continue
                    if expected_ref is not None and v_seg.verified_blobs.get(rowid) != expected_ref:
                        if body_incomplete_err is None:
                            body_incomplete_err = _archive_error(
                                "STORAGE_MIGRATION_SEGMENT_MISMATCH", v_seg.relative_path,
                                "result_body_ref_mismatch",
                                f"archive segment {v_seg.relative_path} does not hold expected blob "
                                f"{expected_ref} for {operation_id}",
                                first_offset=rowid, end_offset=rowid, operation_ids=(operation_id,),
                            )
                        continue
                    verified_proof = ("verified", "", (v_seg.relative_path, v_seg.file_identity, operation_id))
                    break
                if v_err is not None and last_error is None:
                    last_error = v_err
            if verified_proof is not None or hit_budget:
                break

        if hit_budget:
            budget_stop_index = index
            break
        if verified_proof is not None:
            row_verdicts[rowid] = verified_proof
        elif body_incomplete_err is not None and cold_required:
            row_verdicts[rowid] = ("keep", "archive_body_missing", body_incomplete_err)
            _record_segment_error(errors_by_key, body_incomplete_err, rowid, operation_id)
        elif last_error is not None:
            reason = ("archive_segment_missing" if last_error["code"] == "STORAGE_MIGRATION_SEGMENT_MISSING"
                      else "archive_segment_mismatch")
            row_verdicts[rowid] = ("keep", reason, last_error)
            _record_segment_error(errors_by_key, last_error, rowid, operation_id)
        elif (body_incomplete_err is not None or formally_retired) and not cold_required:
            row_verdicts[rowid] = ("retired", "", None)
        else:
            ref_path = str((bounded or unbounded)[0].get("relative_path") or "/".join(_MANIFEST_PARTS))
            err = _archive_error(
                "STORAGE_MIGRATION_SEGMENT_MISMATCH", ref_path, "operation_not_in_segment",
                f"operation {operation_id} (rowid {rowid}) not found in covering archive segment {ref_path}",
                first_offset=rowid, end_offset=rowid, operation_ids=(operation_id,),
            )
            row_verdicts[rowid] = ("keep", "archive_operation_missing", err)
            _record_segment_error(errors_by_key, err, rowid, operation_id)

    return RuntimeArchiveBatchGuard(
        owner_root=owner_root, view=view, row_verdicts=row_verdicts,
        errors_by_key=errors_by_key, budget_stop_index=budget_stop_index,
    )


# 函数用途: 写事务提交前复核 runtime.db 代际与 manifest.json 身份（同一事务只查一次）。
def _confirm_manifest_and_generation(owner_root: Path, view: RuntimeArchivePolicyView,
                                     precommit_state: dict) -> tuple[bool, dict | None]:
    cached = precommit_state.get("manifest")
    if cached is not None:
        return cached
    manifest_rel = "/".join(_MANIFEST_PARTS)
    if runtime_archive_generation(owner_root) != view.generation:
        err = _archive_error("STORAGE_MIGRATION_SEGMENT_INVALID", manifest_rel, "generation_changed",
                             "runtime.db generation changed before commit")
        result = (False, err)
    else:
        try:
            current_id = _manifest_lstat(owner_root)
        except OSError as exc:
            err = _archive_error("STORAGE_MIGRATION_MANIFEST_UNREADABLE", manifest_rel, "manifest_unreadable",
                                 f"manifest changed or unreadable before commit: {exc}")
            result = (False, err)
        else:
            result = (current_id == view.manifest_identity, None)
    precommit_state["manifest"] = result
    return result


# 函数用途: 写事务提交前复核已验证冷段仍在盘且文件身份未变（同段同事务只做一次 lstat）。
def _confirm_segment_identity(owner_root: Path, relative_path: str, expected_identity: tuple[int, int, int, int],
                              precommit_state: dict, *, rowid: int, operation_id: str) -> tuple[bool, dict | None]:
    checked = precommit_state.setdefault("segments", {})
    if relative_path in checked:
        return checked[relative_path]
    target = Path(owner_root).resolve() / relative_path
    err = None
    try:
        info = os.lstat(target)
    except FileNotFoundError as exc:
        err = _archive_error("STORAGE_MIGRATION_SEGMENT_MISSING", relative_path, "segment_missing_before_commit",
                             f"archive segment {relative_path} disappeared before commit: {exc}",
                             first_offset=rowid, end_offset=rowid, operation_ids=(operation_id,))
    except OSError as exc:
        err = _archive_error("STORAGE_MIGRATION_SEGMENT_INVALID", relative_path, "segment_unreadable_before_commit",
                             f"archive segment {relative_path} unreadable before commit: {exc}",
                             first_offset=rowid, end_offset=rowid, operation_ids=(operation_id,))
    else:
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != expected_identity:
            err = _archive_error("STORAGE_MIGRATION_SEGMENT_MISMATCH", relative_path, "segment_changed_before_commit",
                                 f"archive segment {relative_path} changed or truncated before commit",
                                 first_offset=rowid, end_offset=rowid, operation_ids=(operation_id,))
    res = (err is None, err)
    checked[relative_path] = res
    return res


# LLM: 页回收只在增量模式的库上进行（auto_vacuum=0 的旧库需离线重建，另见报告）；每片页数上限由维护分片字节预算
#   retention_scan_slice_bytes 按页大小折算（默认 8 MiB / 4 KiB = 2048 页），实际一片不超过它也不超过既有的
#   LOCAL_STORE_INCREMENTAL_VACUUM_PAGES_COUNT。写入沿调用方的写门；库忙时不等待，如实返回延期原因。
# 函数用途: 推进一片有界页回收，返回主控记录的页回收事实。
def reclaim_runtime_pages_slice(owner_root: Path, *, config: object = None,
                                run_write: Callable[[Callable[[], None]], object] | None = None) -> dict:
    import sqlite3

    from ..io.sqlite_connection import sqlite_error_details
    from ..local_storage.maintenance import (
        LOCAL_STORE_INCREMENTAL_VACUUM_PAGES_COUNT,
        _local_store_vacuum_state,
    )
    from .repository import RuntimeRepository

    repo = RuntimeRepository(runtime_db_path(Path(owner_root)), existing_only=True)
    with repo._runtime_connection() as conn:
        mode, free, _pages, page_size = _local_store_vacuum_state(conn)
    slice_bytes = getattr(config, "retention_scan_slice_bytes", None) or default_config_int("retention_scan_slice_bytes")
    limit = max(1, int(slice_bytes) // max(1, int(page_size)))
    facts = {"auto_vacuum": mode, "eligible_freelist_before": free if mode == 2 else 0, "pages_released": 0,
             "configured_page_limit": limit,
             "maximum_slice_pages": min(limit, LOCAL_STORE_INCREMENTAL_VACUUM_PAGES_COUNT)}
    if mode != 2 or free <= 0:
        return facts

    def release() -> None:
        with repo._runtime_connection() as conn:
            conn.execute(f"PRAGMA incremental_vacuum({facts['maximum_slice_pages']})").fetchall()
            conn.commit()
            facts["pages_released"] = max(0, free - _local_store_vacuum_state(conn)[1])

    try:
        (run_write or (lambda operation: operation()))(release)
    except sqlite3.OperationalError as exc:
        category = sqlite_error_details(exc).get("category")
        if category not in {"busy", "locked"}:
            raise
        facts["deferred_reason"] = category
    return facts
