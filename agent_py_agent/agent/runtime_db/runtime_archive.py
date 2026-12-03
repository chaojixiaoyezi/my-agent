# LLM: B2 rtdb（Astra-2 A02）：tool_operations 的无损冷档是清单域 runtime 的一步。只读打开 runtime.db，沿 rowid 把
#   已不再变化的行（终态、已结算、非待人工核对）原样（13 列，outcome_json 一字不改）连同外置正文写进按月封存的 JSONL
#   段；清单由主控单写，这里只返回新段、续点与域状态。仍可能变化的行（UNKNOWN、执行中、效果未知的失败）不进冷档：
#   续点越过它，行号记进域状态的待补封存表（B2-RUNTIME-02），之后每片先复查这张表，结算了的补封存后移出。“续点之下、
#   且不在待补表里”即已封存，热行删除只认这一口径。待补表以 retention_scan_slice_entries 封顶，满了就停在下一条
#   未定行之前；主控还没回传过域状态时上限为 0，与只认续点的旧口径一致。源换了物理代（文件身份变了）就从 0 重开；
#   表尾的追加在上一快照封存完后由下一片延长快照末端补上。
# 模块用途: 在预算内推进 runtime.db tool_operations 的无损冷档，并给出清单发布后的已封存续点与有界页回收事实。

from __future__ import annotations

import base64
import hashlib
import json
import math
import time
from collections.abc import Callable
from contextlib import ExitStack, closing
from datetime import UTC, datetime
from pathlib import Path

from ..common.nofollow_fs import read_bytes_beneath, write_bytes_atomic_beneath
from ..settings.defaults import default_config_int
from .operations import OP_CANCELLED, OP_FAILED, OP_SUCCEEDED
from .schema import runtime_db_identity, runtime_db_path

# 清单（主控单写）与冷档段目录，均相对 owner 根；段目录下一级是 YYYY-MM。
_MANIFEST_PARTS = ("data", "storage-migration", "manifest.json")
_ARCHIVE_PARTS = ("data", "runtime", "archive")
_BLOB_PARTS = ("data", "tool_operation_results")
# 主控清单的结构版本（与 storage_migration.MANIFEST_SCHEMA 一致）；版本不符一律按“无已校验覆盖”处理。
_MANIFEST_SCHEMA = "storage_migration.v1"
_COLUMNS = ("operation_id", "agent_run_id", "attempt_id", "attempt_generation", "tool_operation_generation",
            "operation_type", "canonical_scope", "status", "handler_started_at", "settled_at", "outcome_json",
            "created_at", "updated_at")
# 域状态（主控原样保存在 domains.runtime.domain_state）里“续点之下尚未封存”的行号表键名。
_PENDING_KEY = "pending_rowids"
# B2 wave 2：旧 NONE 库空闲重建（legacy_rebuild）换名后的连续性记录（owner 根下）：新物理代沿用旧代的封存覆盖。
#   只在换名前已核对两边 (rowid, operation_id) 集合摘要一致时写出；旧版本不读取它。
_CONTINUITY_NAME = "runtime.db.archive-continuity.json"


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


# 函数用途: 按插入时间取 UTC 年月作封存段的期间目录；时间不可用时归到 1970-01。
def _period(created_at) -> str:
    try:
        stamp = float(created_at)
        if math.isfinite(stamp) and stamp >= 0:
            return datetime.fromtimestamp(stamp, UTC).strftime("%Y-%m")
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return "1970-01"


# 类用途: 引用的外置正文此刻读不出或校验不符（未了结的封存义务），本片停在该行之前。
class _BodyUnavailable(Exception):
    pass


# LLM: Astra-1 B2-RUNTIME-01：读失败（EIO、链接被拒等）或摘要不符不能记成“缺失”——否则续点越过该行，之后热行删除、
#   blob 回收会毁掉唯一的完整正文。这两种情况抛出 _BodyUnavailable，由调用方停片报错、保留原行与引用、下片重试；
#   只有文件确实不存在（ENOENT，正文早已丢失，再等也回不来）才如实记 missing，封存不会让任何现存内容变少。
# 函数用途: 读取并按摘要校验一份外置正文，返回冷档里随行携带的正文记录。
def _blob_record(owner_root: Path, ref: str) -> dict:
    digest = ref[7:] if isinstance(ref, str) and ref.startswith("sha256:") else ""
    if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
        raise _BodyUnavailable("invalid_reference")
    try:
        data = read_bytes_beneath(owner_root, (*_BLOB_PARTS, digest[:2], digest + ".json"))
    except FileNotFoundError:
        data = None
    except OSError as exc:
        raise _BodyUnavailable(f"unreadable:{type(exc).__name__}:{exc.errno}") from exc
    if data is None:
        return {"ref": ref, "missing": True}
    if hashlib.sha256(data).hexdigest() != digest:
        raise _BodyUnavailable("digest_mismatch")
    try:
        return {"ref": ref, "text": data.decode("utf-8")}
    except UnicodeDecodeError:
        return {"ref": ref, "base64": base64.b64encode(data).decode("ascii")}


def _prepare_segments(generation: str, groups: dict) -> list:
    """先生成各月段的真实字节。配额准入可同时覆盖这一片的所有目标。"""
    tag = hashlib.sha256(generation.encode("utf-8")).hexdigest()[:12]
    segments = []
    for period, lines in sorted(groups.items()):
        lines.sort()
        first, end = lines[0][0], lines[-1][0]
        parts = (*_ARCHIVE_PARTS, period, f"tool_operations-{tag}-{first}-{end}.jsonl")
        data = b"".join(line for _, line in lines)
        segment = {"relative_path": "/".join(parts), "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
                   "rows": len(lines), "period": period, "first_offset": first, "end_offset": end}
        segments.append((segment, data))
    return segments


# 函数用途: 取域状态里续点之下尚未封存的行号（升序去重）；结构不符时返回 None。
def _pending_rowids(domain_state: object) -> list[int] | None:
    rowids = domain_state.get(_PENDING_KEY) if isinstance(domain_state, dict) else None
    if not isinstance(rowids, list) or any(type(rowid) is not int or rowid <= 0 for rowid in rowids):
        return None
    return sorted(set(rowids))


# 函数用途: 把一行 tool_operations（含外置正文）编成冷档 JSONL 行，返回期间目录与字节；正文不可用时抛出 _BodyUnavailable。
def _archive_line(owner_root: Path, rowid: int, payload: dict, ref) -> tuple[str, bytes]:
    line = {"payload": payload, "source_offset": rowid}
    if ref:
        line["result_blob"] = _blob_record(owner_root, ref)
    return _period(payload["created_at"]), (json.dumps(line, ensure_ascii=False, separators=(",", ":"))
                                             + "\n").encode("utf-8")


# LLM: 读事务只拿快照、不占写锁；每批之间看 should_yield 与 deadline，条数与字节两项预算封顶。外置正文随行写入同一行的
#   result_blob 字段（payload 仍是原样 13 列），以便热行删除、blob 回收之后冷档仍自足。先复查待补封存表再沿续点推进；
#   待补行与续点推进各自只封存一次，段内按行号排序。
# 函数用途: 在预算内推进本域旧数据的无损封存一片（可续跑、可让步）。
def prepare_runtime_archive_slice(owner_root: Path, *, state: dict, max_rows: int, max_bytes: int,
                                  deadline: float, should_yield: Callable[[], bool]) -> dict:
    from .repository import RuntimeRepository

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
    if pending is None:
        receipt["error"] = {"code": "RUNTIME_ARCHIVE_STATE_INVALID",
                            "message": f"domain_state.{_PENDING_KEY} is not a list of positive row ids"}
        return receipt
    receipt["domain_state"] = {_PENDING_KEY: pending.copy()}
    if not runtime_db_path(owner_root).is_file():
        return receipt
    entries = default_config_int("retention_scan_slice_entries")
    cap = entries if isinstance(raw_state, dict) else 0
    repo = RuntimeRepository(runtime_db_path(owner_root), read_only=True)
    groups: dict[str, list[tuple[int, bytes]]] = {}

    # 函数用途: 把一行编进本片分组并计入预算；正文不可用时返回 False（本片尚无进展则记错误），调用方停在该行之前。
    def take(rowid: int, payload: dict, ref) -> bool:
        try:
            period, encoded = _archive_line(owner_root, rowid, payload, ref)
        except _BodyUnavailable as exc:
            if not receipt["rows"]:
                receipt["error"] = {"code": "RUNTIME_ARCHIVE_RESULT_BODY_UNAVAILABLE", "message": (
                    f"operation {payload['operation_id']} result body {ref} not archived: {exc}")}
            return False
        groups.setdefault(period, []).append((rowid, encoded))
        receipt["rows"] += 1
        receipt["bytes"] += len(encoded)
        return True

    with repo._runtime_connection() as conn:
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
        stop = should_yield()
        receipt["yielded"] = stop
        stop = stop or time.monotonic() >= deadline
        if pending and not stop:
            # 先复查待补表：已结算的补封存并移出；行已不在热库的没有可封存的内容，同样移出；其余原样保留。
            found = {row[0]: row for row in conn.execute(
                f"{select} WHERE t.rowid IN ({','.join('?' for _ in pending)})", pending).fetchall()}
            kept = []
            for rowid in pending:
                row = found.get(rowid)
                if row is None:
                    continue
                payload = dict(zip(_COLUMNS, row[1:-1], strict=True))
                if stop or not _immutable(payload["status"], payload["settled_at"], payload["outcome_json"]):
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
            if should_yield():
                receipt["yielded"] = True
                break
            if time.monotonic() >= deadline:
                break
            # 一条回执可大于整片字节预算，逐行取数避免为首片预读整批大正文。
            found_row = False
            with closing(conn.execute(query, (highwater, snapshot_end, min(batch, max_rows - receipt["rows"])))) as rows:
                for row in rows:
                    found_row = True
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
        # 读快照里的可回收空闲页（只有增量模式的库能回收）：本片若不做页回收，据此回报是否仍待回收；只读两个 PRAGMA。
        reclaimable = (int(conn.execute("PRAGMA auto_vacuum").fetchone()[0]) == 2
                       and int(conn.execute("PRAGMA freelist_count").fetchone()[0]) > 0)
    if groups:
        receipt["retained_segments"] = _prepare_segments(generation, groups)
        # 新增/已结算待补行也只在整片准入后前移。保存的仅是本片开始时的覆盖。
        receipt["copy_start"] = {"source_highwater": receipt["source_highwater"], "domain_state": receipt["domain_state"]}
    receipt.update(snapshot_end=snapshot_end, source_highwater=highwater, domain_state={_PENDING_KEY: pending},
                   complete=highwater >= snapshot_end and not pending)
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
