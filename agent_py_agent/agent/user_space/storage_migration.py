# 模块用途: owner 级存储迁移清单的唯一写者：按预算推进各域无损封存，独立核验封存段，并记录让步、续跑与页回收观测。
from __future__ import annotations

import hashlib
import importlib
import os
import re
import stat
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from ..common.json_io import (
    locked_json_path,
    read_json_object_report,
    write_json_file_atomic_unlocked,
)

# 清单相对 owner 根目录的位置；旧版本不读取该目录，回退后原布局保持有效。
MANIFEST_PARTS = ("data", "storage-migration", "manifest.json")
# owner 级推进锁的逻辑路径（实际锁文件为同名 .lock）：Gateway 线程与 CLI 维护入口跨进程互斥，同一 owner 同时只有一个推进者。
_RUNNER_LOCK_PARTS = ("data", "storage-migration", "runner")
MANIFEST_SCHEMA = "storage_migration.v1"
# 各域推进次序：调度历史、运行库工具操作、审计日志、工具调用遥测。
DOMAIN_ORDER = ("scheduler", "runtime", "audit", "tools")
# 域入口惰性解析（"模块:函数"，相对 agent 包）；入口缺失时该域记为不可用，不影响其他域。
DOMAIN_BINDINGS: dict[str, str] = {
    "scheduler": "scheduler.history_archive:advance_scheduler_archive_slice",
    "runtime": "runtime_db.runtime_archive:advance_runtime_archive_slice",
    "audit": "audit.migration_slices:advance_audit_archive_slice",
    "tools": "audit.migration_slices:advance_tools_archive_slice",
}
# 调度 store.json 升级前原像的取得入口（调度域在本版本首次写 store.json 之前留存）；清单只发布一次。
STORE_SNAPSHOT_BINDING = "scheduler.history_archive:store_preimage_record"
# 域源文件相对 owner 根的位置，只用于判断前台是否在两片之间写入（廉价 stat，不读内容）。
DOMAIN_SOURCES: dict[str, tuple[tuple[str, ...], ...]] = {
    "scheduler": (("data", "scheduler", "history.jsonl"),),
    "runtime": (("runtime.db",), ("runtime.db-wal",)),
    "audit": (("logs", "audit", "audit.jsonl"),),
    "tools": (("data", "telemetry", "tool_calls.jsonl"),),
}
_STATES = frozenset({"detected", "copying", "catching_up", "verified", "retired"})
_DATE_PART = re.compile(r"\d{4}-\d\d(?:-\d\d)?")
_SEGMENT_INT_FIELDS = ("bytes", "rows", "first_offset", "end_offset")
# 核验封存段时每次读取的块大小。
_SEGMENT_READ_CHUNK_BYTES = 1024 * 1024
# 预算核算允许的计量抖动百分比（线程 CPU 计时与墙钟采样不同步）。
_CPU_BUDGET_TOLERANCE_PERCENT = 10

# 本进程内各 owner/域是否已推进过（首片写续跑回执）；进程重启即清空。
_STARTED: set[tuple[str, str]] = set()
# 本进程内各 owner/域上一片结束时观测到的源签名，用于识别前台在两片之间的写入。
_SOURCE_SIGNATURES: dict[tuple[str, str], tuple] = {}
# 本进程内各 owner 上一片是否因前台让步而暂停。
_PAUSED: dict[str, bool] = {}
# 本进程内各 owner 的安静片检查点：轮转游标（连同其所依据的清单修订号）与尚未落盘的让步/预算观测增量；
#   安静片（无新段、无覆盖/代次/状态变化、无错误转换）不重写清单，下一次有实质变化的写入时一并落盘。
_QUIET: dict[str, dict] = {}
# 最近读写过的一份清单（单项缓存，按文件身份校验）；安静片不重复解析整份清单。
_MANIFEST_CACHE: dict[str, tuple] = {}
# 本进程内各 owner/域最近一次追平（续点到达快照末尾）时的源签名与 UTC 月份；追平后的域只在尾部够一片字节预算、
#   跨月或源被替换/截短时才再推进，免得每次唤醒都为几行新数据封一个小段并重写清单。同一基准也随域记录落盘（caught_up），
#   新进程（Gateway 重启、每条命令一个进程的 CLI）没有进程内基准时按落盘基准判断。
_CAUGHT_UP: dict[tuple[str, str], tuple] = {}
_STATE_LOCK = threading.Lock()
# 域记录里需要落盘的字段；其余（预算、时间戳）只随实质变化一起写。
_DURABLE_FIELDS = ("state", "source_generation", "snapshot_end", "source_highwater", "verified_once", "domain_state")
# 进程内前台活动计数（Gateway 请求/回合进入与退出时维护）。
_FOREGROUND = {"active": 0, "arrivals": 0}


class StorageMigrationError(Exception):
    """清单或封存段不满足合同时的结构化错误。"""

    # 函数用途: 记录稳定错误码与说明。
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


# 函数用途: 返回 owner 根下的迁移清单路径。
def manifest_path(owner_root: Path) -> Path:
    return Path(owner_root).joinpath(*MANIFEST_PARTS)


# 函数用途: 生成空清单骨架。
def _skeleton() -> dict:
    return {"schema": MANIFEST_SCHEMA, "revision": 0, "domains": {}, "store_snapshot": None,
            "contract_observations": {}, "cursor": {"next_domain": DOMAIN_ORDER[0]}}


# LLM: 清单损坏时不静默重建：重建会丢掉已核验覆盖，故按错误上抛，由调用方记录并跳过本 owner。
# 函数用途: 读取迁移清单；不存在时返回空骨架。
def read_manifest(owner_root: Path) -> dict:
    path = manifest_path(owner_root)
    if not path.exists():
        return _skeleton()
    try:
        report = read_json_object_report(path, context="storage_migration.read_manifest")
    except OSError as exc:
        raise StorageMigrationError("STORAGE_MIGRATION_MANIFEST_UNREADABLE", f"{type(exc).__name__}: {exc}") from exc
    if report.load_error is not None:
        raise StorageMigrationError("STORAGE_MIGRATION_MANIFEST_UNREADABLE", str(report.load_error.get("code") or "malformed"))
    current = report.payload
    if current.get("schema") != MANIFEST_SCHEMA or not isinstance(current.get("domains"), dict):
        raise StorageMigrationError("STORAGE_MIGRATION_MANIFEST_UNREADABLE", "unexpected manifest schema")
    merged = _skeleton()
    merged.update(current)
    return merged


# LLM: 读-改-写全程持清单锁；mutate 只改传入副本，异常时不落盘。
# 函数用途: 在清单锁内原子更新迁移清单并递增修订号。
def update_manifest(owner_root: Path, mutate: Callable[[dict], None]) -> dict:
    path = manifest_path(owner_root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with locked_json_path(path):
        current = read_manifest(owner_root)
        mutate(current)
        current["revision"] = int(current.get("revision") or 0) + 1
        current["updated_at"] = time.time()
        write_json_file_atomic_unlocked(path, current)
    return current


# 函数用途: 取清单文件身份（设备、inode、大小、修改时间）；不存在时为 None。
def _manifest_identity(owner_root: Path) -> tuple | None:
    try:
        info = os.stat(manifest_path(owner_root), follow_symlinks=False)
    except FileNotFoundError:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


# LLM: 编排器是清单唯一写者；文件身份与本进程最近读写时一致即复用缓存（只读使用），否则重读。
# 函数用途: 读取迁移清单，安静片命中缓存时不重新解析。
def _load_manifest(owner_root: Path) -> dict:
    key = str(owner_root)
    identity = _manifest_identity(owner_root)
    with _STATE_LOCK:
        cached = _MANIFEST_CACHE.get("entry")
    if identity is not None and cached is not None and cached[:2] == (key, identity):
        return cached[2]
    manifest = read_manifest(owner_root)
    if identity is not None:
        with _STATE_LOCK:
            _MANIFEST_CACHE["entry"] = (key, identity, manifest)
    return manifest


# 函数用途: 写入清单并把写入内容记入缓存。
def _publish_manifest(owner_root: Path, mutate: Callable[[dict], None]) -> dict:
    written = update_manifest(owner_root, mutate)
    identity = _manifest_identity(owner_root)
    with _STATE_LOCK:
        _MANIFEST_CACHE["entry"] = (str(owner_root), identity, written)
    return written


# 函数用途: 记下一片安静片的轮转游标与观测增量，留待下一次实质写入时落盘。
def _note_quiet(key: str, manifest: dict, cursor: str, deltas: dict) -> None:
    with _STATE_LOCK:
        pending = _QUIET.setdefault(key, {"yield": {}})
        pending["cursor"] = cursor
        pending["revision"] = manifest.get("revision")
        for name, value in deltas.items():
            pending["yield"][name] = pending["yield"].get(name, 0) + value


# 函数用途: 错误的稳定身份（码与说明，不含时间）；只在错误出现、变化或恢复时落盘。
def _error_identity(error: object) -> tuple | None:
    return (error.get("code"), error.get("message")) if isinstance(error, dict) else None


# 函数用途: 判断合并后的域记录相对上一版是否有需要落盘的变化。
def _domain_changed(previous: dict, merged: dict) -> bool:
    if any(previous.get(name) != merged.get(name) for name in _DURABLE_FIELDS):
        return True
    if len(previous.get("sealed_segments", [])) != len(merged.get("sealed_segments", [])):
        return True
    return _error_identity(previous.get("last_error")) != _error_identity(merged.get("last_error"))


# 函数用途: Gateway 前台请求或回合开始时登记前台活动。
def note_foreground_start() -> None:
    with _STATE_LOCK:
        _FOREGROUND["active"] += 1
        _FOREGROUND["arrivals"] += 1


# 函数用途: Gateway 前台请求或回合结束时撤销前台活动登记。
def note_foreground_end() -> None:
    with _STATE_LOCK:
        _FOREGROUND["active"] = max(0, _FOREGROUND["active"] - 1)


# LLM: 包住一次前台请求/回合的执行区间；挂起等待（停泊）期间仍算前台在进行，迁移按片让步但不会饿死。
# 函数用途: 在执行区间内登记前台活动，退出时撤销。
@contextmanager
def foreground_activity() -> Iterator[None]:
    note_foreground_start()
    try:
        yield
    finally:
        note_foreground_end()


# 函数用途: 判断本进程当前是否有前台活动。
def foreground_active() -> bool:
    with _STATE_LOCK:
        return _FOREGROUND["active"] > 0


# 函数用途: 取某域源文件的廉价签名（大小与修改时间），不存在的文件记为空。
def _source_signature(owner_root: Path, domain: str) -> tuple:
    parts = []
    for relative in DOMAIN_SOURCES.get(domain, ()):
        try:
            info = os.stat(Path(owner_root).joinpath(*relative), follow_symlinks=False)
        except OSError as exc:
            # 不存在记为空；其他 stat 故障只记错误号，由该域入口如实报错，不让本片在入口前中断而卡住其他域。
            parts.append(None if isinstance(exc, FileNotFoundError) else ("stat_error", exc.errno))
            continue
        parts.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
    return tuple(parts)


# 函数用途: 惰性解析域入口；仅入口模块缺失时返回 None。
def _resolve(domain: str) -> Callable | None:
    return _resolve_binding(DOMAIN_BINDINGS.get(domain))


# 函数用途: 惰性解析"模块:函数"入口；仅入口模块缺失时返回 None。
def _resolve_binding(target: str | None) -> Callable | None:
    if not target:
        return None
    module, attribute = target.split(":")
    module_name = "agent_py_agent.agent." + module
    try:
        loaded = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name and (module_name == exc.name or module_name.startswith(exc.name + ".")):
            return None
        raise
    return getattr(loaded, attribute, None)


# LLM: 只认 owner 内、含日期目录、非链接的普通文件；按全文 SHA-256 与行数独立复核，不信任域入口自报。
# 函数用途: 独立核验一个封存段并返回规范化记录。
def verify_segment(owner_root: Path, segment: object) -> dict:
    if not isinstance(segment, dict) or not isinstance(segment.get("relative_path"), str):
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_INVALID", "segment record shape")
    record = _digest_owner_file(owner_root, segment["relative_path"], dated=True)
    size, rows = record["bytes"], record["rows"]
    if segment.get("sha256") != record["sha256"] or segment.get("bytes", size) != size or segment.get("rows", rows) != rows:
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_MISMATCH", f"segment {record['relative_path']} does not match its receipt")
    for key in ("period", "first_offset", "end_offset", "source_generation"):
        if key in segment:
            record[key] = segment[key]
    return record


# 函数用途: 复核 owner 内一个普通文件（相对路径、不越界、非链接，可要求日期目录），返回摘要、字节数与行数。
def _digest_owner_file(owner_root: Path, relative_path: str, *, dated: bool) -> dict:
    root = Path(owner_root).resolve()
    relative = Path(relative_path)
    if relative.is_absolute() or ".." in relative.parts:
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_INVALID", "segment path escapes owner root")
    if dated and not any(_DATE_PART.fullmatch(part) for part in relative.parts[:-1]):
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_INVALID", "segment path lacks a date directory")
    path = root / relative
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_INVALID", f"{type(exc).__name__}: {exc}") from exc
    if not stat.S_ISREG(info.st_mode) or path.resolve().parent != path.parent.resolve() or not path.resolve().is_relative_to(root):
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_INVALID", "segment is not a regular file inside the owner root")
    digest = hashlib.sha256()
    rows = 0
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(_SEGMENT_READ_CHUNK_BYTES):
            digest.update(chunk)
            rows += chunk.count(b"\n")
            size += len(chunk)
    return {"relative_path": relative.as_posix(), "sha256": digest.hexdigest(), "bytes": size, "rows": rows}


# LLM: 原像由调度域一次性留存、永不覆盖；这里取其回执并独立复核字节摘要，失败只记错误、不影响各域推进。
# 函数用途: 取得并核验调度 store.json 的升级前原像，返回 (清单记录, 错误)。
def _store_snapshot(owner_root: Path, now: float) -> tuple[dict | None, dict | None]:
    try:
        hook = _resolve_binding(STORE_SNAPSHOT_BINDING)
        record = None if hook is None else hook(owner_root)
        if record is None:
            return None, None
        verified = _digest_owner_file(owner_root, str(record.get("relative_path") or ""), dated=False)
        if record.get("sha256") != verified["sha256"]:
            raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_MISMATCH", "store preimage does not match its receipt")
    except Exception as exc:
        return None, {"code": "STORAGE_MIGRATION_STORE_SNAPSHOT_FAILED", "message": f"{type(exc).__name__}: {exc}"[:300],
                      "at": now}
    return {"relative_path": verified["relative_path"], "sha256": verified["sha256"], "bytes": verified["bytes"],
            "schema": record.get("schema"), "revision": record.get("revision"), "at": now}, None


# LLM: 先认域入口的结构化错误（其成功字段可能为空或沿用旧值，不能当成功校验），按域错误码原样上抛，不推进覆盖。
# 函数用途: 校验域入口回执的字段类型，拒绝布尔冒充整数。
def _checked_result(result: object) -> dict:
    if not isinstance(result, dict):
        raise StorageMigrationError("STORAGE_MIGRATION_STEP_INVALID", "step result is not a mapping")
    failure = result.get("error")
    if failure is not None:
        code = failure.get("code") if isinstance(failure, dict) else None
        if not isinstance(code, str) or not code:
            raise StorageMigrationError("STORAGE_MIGRATION_STEP_INVALID", "error is not a {code, message} mapping")
        raise StorageMigrationError(code, str(failure.get("message") or ""))
    if "domain_state" in result and not isinstance(result["domain_state"], dict):
        raise StorageMigrationError("STORAGE_MIGRATION_STEP_INVALID", "domain_state is not a mapping")
    for key in ("snapshot_end", "source_highwater", "rows", "bytes"):
        if type(result.get(key)) is not int or result[key] < 0:
            raise StorageMigrationError("STORAGE_MIGRATION_STEP_INVALID", f"{key} is not a non-negative integer")
    if not isinstance(result.get("source_generation"), str) or not result["source_generation"]:
        raise StorageMigrationError("STORAGE_MIGRATION_STEP_INVALID", "source_generation is missing")
    if result["source_highwater"] > result["snapshot_end"]:
        raise StorageMigrationError("STORAGE_MIGRATION_STEP_INVALID", "highwater exceeds snapshot end")
    if not isinstance(result.get("new_segments", []), list):
        raise StorageMigrationError("STORAGE_MIGRATION_STEP_INVALID", "new_segments is not a list")
    return result


# LLM: 同代内高水位单调；换代只撤销未核验覆盖，已核验封存段保留（其中记录内容不变，按身份去重仍一致）。
# 函数用途: 把一片已核验的推进结果合并进域记录。
def _merge_domain(previous: dict, result: dict, segments: list[dict], *, now: float, budget: dict) -> dict:
    record = dict(previous)
    same_generation = previous.get("source_generation") == result["source_generation"]
    if same_generation and result["source_highwater"] < int(previous.get("source_highwater") or 0):
        raise StorageMigrationError("STORAGE_MIGRATION_STEP_INVALID", "highwater moved backwards within a generation")
    known = {item.get("relative_path") for item in previous.get("sealed_segments", [])}
    sealed = list(previous.get("sealed_segments", []))
    for segment in segments:
        if segment["relative_path"] not in known:
            sealed.append({**segment, "source_generation": result["source_generation"]})
            known.add(segment["relative_path"])
    verified_once = bool(previous.get("verified_once"))
    complete = bool(result.get("complete")) and result["source_highwater"] == result["snapshot_end"]
    if complete:
        state = "verified"
        verified_once = True
    else:
        state = "catching_up" if verified_once else "copying"
    record.update(state=state, source_generation=result["source_generation"], snapshot_end=result["snapshot_end"],
                  source_highwater=result["source_highwater"], sealed_segments=sealed, verified_once=verified_once,
                  last_error=None, effective_budget=budget, updated_at=now)
    # 域自有状态（如高水位之下尚未封存的行）与覆盖同次发布；回执未带时沿用上一版。
    if "domain_state" in result:
        record["domain_state"] = result["domain_state"]
    return record


# 函数用途: 合并前台让步与预算观测计数（增量可累积自多片安静片）。
def _merge_yield(observations: dict, deltas: dict, *, cpu_budget: float) -> None:
    current = dict(observations.get("foreground_yield") or {})
    for name, field_name in (("arrivals", "foreground_arrivals"), ("paused", "paused_slices"),
                             ("resumed", "background_resume_count"), ("slices", "slices")):
        current[field_name] = int(current.get(field_name) or 0) + int(deltas.get(name) or 0)
    current["cpu_seconds"] = float(current.get("cpu_seconds") or 0.0) + float(deltas.get("cpu") or 0.0)
    current["wall_seconds"] = float(current.get("wall_seconds") or 0.0) + float(deltas.get("wall") or 0.0)
    current["effective_cpu_budget"] = cpu_budget
    current["cpu_time_in_budget"] = (current["cpu_seconds"]
                                     <= cpu_budget * current["wall_seconds"] * (1 + _CPU_BUDGET_TOLERANCE_PERCENT / 100))
    observations["foreground_yield"] = current


# LLM: 一片只推进一个域；前台活动或源在两片之间被外部写入时本片让步，下一片再恢复。
# LLM: 域入口跑过的每一片之后游标都轮转到下一域；域错误与异常只记在本域，不推进其覆盖，其他域照常前进。
# LLM: 只有实质变化才重写清单：新段、覆盖/代次/状态/域自有状态变化、错误出现/变化/恢复、续跑回执、页回收、原像发布。
#   其余（暂停片、无新数据的片、同一错误重复）只更新进程内检查点（游标与观测增量），并入下一次实质写入。
# LLM: 墙钟包含片后节流睡眠，CPU 只计本线程，故 cpu/wall 即实际后台 CPU 份额。
# LLM: 同一 owner 同一时刻只有一个推进者（Gateway 线程或 CLI 维护入口，可跨进程）：先非阻塞取 owner 级推进锁，拿不到即返回
#   reason=busy；两个推进者从同一续点各跑一片会重复封段，并互相覆盖清单里的域记录。
# 函数用途: 按预算推进一个 owner 的一片存储迁移，有实质变化时提交清单。
def run_storage_migration_slice(owner_root: Path, *, max_rows: int, max_bytes: int, slice_seconds: float,
                                cpu_budget: float, now: float | None = None) -> dict:
    owner_root = Path(owner_root)
    with ExitStack() as held:
        try:
            held.enter_context(locked_json_path(owner_root.joinpath(*_RUNNER_LOCK_PARTS), blocking=False))
        except BlockingIOError:
            # 另一推进者（别的进程或线程）正在推进本 owner：本片让出，不读不写清单，也不计让步观测。
            return {"domain": None, "yielded": False, "error": None, "segments": 0, "rows": 0, "complete": False,
                    "reason": "busy"}
        return _run_storage_migration_slice_locked(owner_root, max_rows=max_rows, max_bytes=max_bytes,
                                                   slice_seconds=slice_seconds, cpu_budget=cpu_budget, now=now)


# LLM: Gateway 线程与 CLI 维护入口共用同一份片预算：条数/字节/毫秒沿维护分片键，CPU 份额取 storage_migration_cpu_budget_percent；
#   份额为 0 即关闭迁移（返回 None），调用方据此不推进。
# 函数用途: 按已加载配置给出一片迁移的预算参数。
def storage_migration_slice_budget(config: object) -> dict | None:
    cpu_budget = max(0, min(100, int(getattr(config, "storage_migration_cpu_budget_percent", 0) or 0))) / 100.0
    if cpu_budget <= 0:
        return None
    return {"max_rows": max(1, int(getattr(config, "retention_scan_slice_entries", 1) or 1)),
            "max_bytes": max(1024, int(getattr(config, "retention_scan_slice_bytes", 1024) or 1024)),
            "slice_seconds": max(1, int(getattr(config, "retention_scan_slice_ms", 1) or 1)) / 1000.0,
            "cpu_budget": cpu_budget}


# LLM: 持 owner 级推进锁时才进入；清单的读改写仍各自取清单锁。
# 函数用途: 推进本 owner 一片迁移并按需发布清单。
def _run_storage_migration_slice_locked(owner_root: Path, *, max_rows: int, max_bytes: int, slice_seconds: float,
                                        cpu_budget: float, now: float | None) -> dict:
    key = str(owner_root)
    started_wall = time.monotonic()
    started_cpu = time.thread_time()
    current = time.time() if now is None else now
    manifest = _load_manifest(owner_root)
    with _STATE_LOCK:
        pending = _QUIET.get(key)
        pending_cursor = pending.get("cursor") if pending and pending.get("revision") == manifest.get("revision") else None
    domain = _next_domain(manifest, pending_cursor)
    signature = _source_signature(owner_root, domain)
    previous = dict(manifest["domains"].get(domain) or {})
    preimage_pending = domain == "scheduler" and not manifest.get("store_snapshot")
    if (_covered(previous) and previous.get("last_error") is None and not preimage_pending
            and not _catch_up_due(key, domain, signature, current, max_bytes, previous.get("caught_up"))):
        # 已追平且尾部不足一片：新行仍在热源里（无损），本片不调用域入口、不封段、不写清单，也无需让步。
        _note_quiet(key, manifest, _after(domain), {})
        return {"domain": domain, "yielded": False, "error": None, "segments": 0, "rows": 0, "complete": True}
    with _STATE_LOCK:
        last_signature = _SOURCE_SIGNATURES.get((key, domain))
        was_paused = _PAUSED.get(key, False)
    external_write = last_signature is not None and last_signature != signature
    # 连续两片中至多暂停一片：持续前台负载下迁移仍按预算前进，不会饿死。
    arrival = (foreground_active() or external_write) and not was_paused
    if arrival:
        with _STATE_LOCK:
            _PAUSED[key] = True
            _SOURCE_SIGNATURES[(key, domain)] = signature
        pause_cpu = time.thread_time() - started_cpu
        pause_wall = time.monotonic() - started_wall
        pause_wall += _pace(pause_cpu, pause_wall, cpu_budget)
        _note_quiet(key, manifest, domain, {"arrivals": 1, "paused": 1, "slices": 1, "cpu": pause_cpu, "wall": pause_wall})
        return {"domain": domain, "yielded": True, "reason": "foreground"}
    step = _resolve(domain)
    first_in_process = (key, domain) not in _STARTED
    budget = {"max_rows": max_rows, "max_bytes": max_bytes, "slice_seconds": slice_seconds, "cpu_budget": cpu_budget}
    if step is None:
        missing = {"code": "STORAGE_MIGRATION_DOMAIN_UNAVAILABLE", "message": "", "at": current}
        if _error_identity(previous.get("last_error")) == _error_identity(missing):
            _note_quiet(key, manifest, _after(domain), {})
        else:
            # 函数用途: 记录入口缺失的域，跳到下一域。
            def unavailable(data: dict) -> None:
                entry = dict(data["domains"].get(domain) or {"state": "detected"})
                entry["last_error"] = missing
                data["domains"][domain] = entry
                _fold_quiet(data, key, {}, cpu_budget)
                data["cursor"] = {"next_domain": _after(domain)}

            _publish_manifest(owner_root, unavailable)
        return {"domain": domain, "yielded": False, "error": "STORAGE_MIGRATION_DOMAIN_UNAVAILABLE", "segments": 0,
                "rows": 0, "complete": False}
    yielded_inside = {"value": False}
    with _STATE_LOCK:
        arrivals_before = _FOREGROUND["arrivals"]

    # LLM: 片内让步按边沿触发：只有本片开始之后又有新的前台到达才让步。请求工作者在整个请求期间（包括停泊）都持有前台标记，
    #   计数是进程级的；按“有前台在进行”判断时，长请求期间每片在第一批之前就停下（运行域、调度域零行，审计与工具每片封一个
    #   一行段并整份重写清单）。已在进行的请求由片首的暂停照顾（连续两片至多暂停一片），本片照常按预算推进。
    # 函数用途: 域入口在批次之间询问是否需要让步给本片开始后新到的前台。
    def should_yield() -> bool:
        if not yielded_inside["value"]:
            with _STATE_LOCK:
                yielded_inside["value"] = _FOREGROUND["arrivals"] != arrivals_before
        return yielded_inside["value"]

    error = None
    segments: list[dict] = []
    result: dict | None = None
    merged: dict | None = None
    try:
        result = _checked_result(step(owner_root, state=previous, max_rows=max_rows, max_bytes=max_bytes,
                                      deadline=time.monotonic() + slice_seconds, should_yield=should_yield))
        segments = [verify_segment(owner_root, item) for item in result.get("new_segments", [])]
        # 已发布的段路径不可换内容：同路径不同摘要说明域入口覆盖了已封存段，拒绝发布并如实报错。
        sealed = {item.get("relative_path"): item.get("sha256") for item in previous.get("sealed_segments", [])}
        for segment in segments:
            if sealed.get(segment["relative_path"], segment["sha256"]) != segment["sha256"]:
                raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_CONFLICT",
                                            f"segment {segment['relative_path']} was sealed with different content")
        merged = _merge_domain(previous, result, segments, now=current, budget=budget)
    except StorageMigrationError as exc:
        error = {"code": exc.code, "message": exc.message[:300], "at": current}
    except Exception as exc:
        # 域入口或段核验抛出的异常同样只记在本域；不越出本片，免得游标停在这一域上反复失败。
        error = {"code": "STORAGE_MIGRATION_SLICE_FAILED", "message": f"{type(exc).__name__}: {exc}"[:300], "at": current}
    stepped_yield = bool(yielded_inside["value"] or (result or {}).get("yielded"))
    rows = result["rows"] if error is None and result is not None else 0
    snapshot, snapshot_error = None, None
    if preimage_pending:
        snapshot, snapshot_error = _store_snapshot(owner_root, current)
    settled_signature = _source_signature(owner_root, domain)
    # 页回收只在运行域入口里做，每片至多一片页数：入口报告本片之后仍有空闲页待回收（回收未完、库忙延期，或让步、到时而没做
    #   回收时库里仍有空闲页）时本域不算追平，下次到访照常推进，直到一片回收完为止；否则保留期删掉的大量旧行腾出的页要等跨月才再回收。
    reclaim_pending = error is None and (result or {}).get("reclaim_pending") is True
    caught_up = error is None and _covered(merged) and not reclaim_pending
    with _STATE_LOCK:
        _STARTED.add((key, domain))
        _PAUSED[key] = stepped_yield
        _SOURCE_SIGNATURES[(key, domain)] = settled_signature
        if caught_up:
            _CAUGHT_UP[(key, domain)] = (settled_signature, _utc_month(current))
        else:
            _CAUGHT_UP.pop((key, domain), None)
    if error is not None:
        entry = {**previous, "state": previous.get("state", "detected"), "last_error": error}
        changed = _error_identity(previous.get("last_error")) != _error_identity(error)
    else:
        entry = merged
        changed = _domain_changed(previous, merged)
        if caught_up:
            # 追平基准随域记录落盘：只有推进过的片才会走到这里（追平后的域按到期才推进），不增加安静片的写入。
            baseline = {"signature": [None if part is None else list(part) for part in settled_signature],
                        "month": _utc_month(current)}
            changed = changed or previous.get("caught_up") != baseline
            entry = {**entry, "caught_up": baseline}
        elif reclaim_pending and "caught_up" in entry:
            # 回收未完：撤掉落盘基准，新进程到访时同样照常推进。
            entry = {name: value for name, value in entry.items() if name != "caught_up"}
            changed = True
    resume = None
    if (error is None and first_in_process and previous.get("source_generation") == result["source_generation"]
            and int(previous.get("source_highwater") or 0) > 0 and (rows or previous.get("state") != "verified")):
        resume = {"start_offset": int(previous["source_highwater"]), "source_generation": previous["source_generation"],
                  "at": current, "pid": os.getpid()}
        entry = {**entry, "last_resume": resume}
    reclaim = (result or {}).get("page_reclaim") if error is None else None
    reclaimed = isinstance(reclaim, dict) and type(reclaim.get("pages_released")) is int and reclaim["pages_released"] > 0
    snapshot_changed = snapshot is not None or (
        snapshot_error is not None
        and _error_identity(manifest.get("store_snapshot_error")) != _error_identity(snapshot_error))
    cpu = time.thread_time() - started_cpu
    # 节流睡眠计入本片墙钟，清单里的 cpu/wall 即实际后台份额。
    wall = time.monotonic() - started_wall + _pace(cpu, time.monotonic() - started_wall, cpu_budget)
    deltas = {"arrivals": int(stepped_yield), "paused": int(stepped_yield), "resumed": int(was_paused and not stepped_yield),
              "slices": 1, "cpu": cpu, "wall": wall}
    if not (changed or resume or reclaimed or snapshot_changed):
        _note_quiet(key, manifest, _after(domain), deltas)
    else:
        # 函数用途: 把本片结果、续跑回执、页回收、原像与累积观测写入清单。
        def commit(data: dict) -> None:
            observations = data.setdefault("contract_observations", {})
            data["domains"][domain] = entry
            if resume is not None:
                counted = dict(observations.get("restart_resume") or {})
                counted["resumes"] = int(counted.get("resumes") or 0) + 1
                counted["last"] = {"domain": domain, **resume}
                observations["restart_resume"] = counted
            if reclaimed:
                _merge_reclaim(observations, reclaim)
            if snapshot is not None and not data.get("store_snapshot"):
                data["store_snapshot"] = snapshot
                data.pop("store_snapshot_error", None)
            elif snapshot_error is not None:
                data["store_snapshot_error"] = snapshot_error
            _fold_quiet(data, key, deltas, cpu_budget)
            # 严格轮转：受阻于未定行、长积压、让步或出错的域都不独占后续各片；续点在清单里，轮回本域时原地续跑。
            data["cursor"] = {"next_domain": _after(domain)}

        _publish_manifest(owner_root, commit)
    return {"domain": domain, "yielded": stepped_yield, "error": None if error is None else error["code"],
            "segments": len(segments) if error is None else 0, "rows": rows,
            "complete": error is None and bool(result.get("complete"))}


# 函数用途: 把进程内累积的安静片观测与本片增量并入清单，并清空该 owner 的检查点（游标由调用方写本片轮转结果）。
def _fold_quiet(data: dict, key: str, deltas: dict, cpu_budget: float) -> None:
    with _STATE_LOCK:
        pending = _QUIET.pop(key, None)
    total = dict((pending or {}).get("yield") or {})
    for name, value in deltas.items():
        total[name] = total.get(name, 0) + value
    if total:
        _merge_yield(data.setdefault("contract_observations", {}), total, cpu_budget=cpu_budget)


# 函数用途: 合并运行库分片页回收观测（上限取配置值，单片最大值单调取大）。
def _merge_reclaim(observations: dict, facts: object) -> None:
    if not isinstance(facts, dict):
        return
    current = dict(observations.get("runtime_page_reclaim") or {})
    for key in ("eligible_freelist_before", "configured_page_limit"):
        if type(facts.get(key)) is int and facts[key] >= 0:
            current[key] = max(int(current.get(key) or 0), facts[key]) if key == "eligible_freelist_before" else facts[key]
    if type(facts.get("pages_released")) is int and facts["pages_released"] >= 0:
        current["pages_released"] = int(current.get("pages_released") or 0) + facts["pages_released"]
    if type(facts.get("maximum_slice_pages")) is int and facts["maximum_slice_pages"] >= 0:
        current["maximum_slice_pages"] = max(int(current.get("maximum_slice_pages") or 0), facts["maximum_slice_pages"])
    current["slices"] = int(current.get("slices") or 0) + 1
    observations["runtime_page_reclaim"] = current


# 函数用途: 取下一个域：进程内检查点的游标（基于当前清单修订）优先，其次清单游标；已核验的域仍轮转以便追尾。
def _next_domain(manifest: dict, pending_cursor: str | None = None) -> str:
    candidate = pending_cursor or (manifest.get("cursor") or {}).get("next_domain")
    return candidate if candidate in DOMAIN_ORDER else DOMAIN_ORDER[0]


# LLM: 追平后的域：主源（各域第一个文件）出现/消失、不可读、被替换（设备/inode 变）或截短立即推进（新代次）；否则尾部增长
#   达一片字节预算或跨 UTC 月才推进。附属文件（运行库的 -wal）只计字节增长、缺失按 0：SQLite 在最后一个连接关闭时删掉
#   WAL、下次写入再建新 inode，前台连接空闲关闭的节拍会让它每轮来去一次，不能当作源被替换。
#   本进程首次见到该域时推进一次以建立基准。以后若给这些热源加轮转/截短，必须先封存尾部再轮转。
# 函数用途: 判断已追平的域是否到了再推进的时候。
def _catch_up_due(key: str, domain: str, signature: tuple, now: float, threshold_bytes: int,
                  durable: object = None) -> bool:
    with _STATE_LOCK:
        baseline = _CAUGHT_UP.get((key, domain))
    if baseline is None:
        baseline = _durable_baseline(durable)
    if baseline is None:
        return True
    caught_signature, month = baseline
    if month != _utc_month(now) or len(caught_signature) != len(signature):
        return True
    primary_before, primary_after = caught_signature[0], signature[0]
    if not _stat_identity(primary_before) or not _stat_identity(primary_after):
        if primary_before != primary_after:
            return True
    elif primary_before[:2] != primary_after[:2] or primary_after[2] < primary_before[2]:
        return True
    growth = sum(max(0, _stat_size(after) - _stat_size(before))
                 for before, after in zip(caught_signature, signature, strict=True))
    return growth >= threshold_bytes


# 函数用途: 读出域记录里落盘的追平基准（源签名与 UTC 月份）；缺失或格式不对时返回 None（按到期处理）。
def _durable_baseline(record: object) -> tuple | None:
    if not isinstance(record, dict):
        return None
    signature, month = record.get("signature"), record.get("month")
    if not isinstance(signature, list) or not isinstance(month, str):
        return None
    parts = []
    for part in signature:
        if part is not None and not isinstance(part, list):
            return None
        parts.append(None if part is None else tuple(part))
    return tuple(parts), month


# 函数用途: 判断源签名的一项是否是完整的 (设备, inode, 大小, 修改时间) 记录（缺失或不可读时不是）。
def _stat_identity(part: object) -> bool:
    return isinstance(part, tuple) and len(part) == 4


# 函数用途: 取源签名一项的字节数；缺失或不可读按 0 计。
def _stat_size(part: object) -> int:
    return int(part[2]) if _stat_identity(part) else 0


# LLM: “已追平”按覆盖判断，不看状态词：续点到达快照末尾即追平。运行域高水位之下有未定行时，域入口如实报 complete=False、
#   状态停在 copying，但这些行仍在热源里且被删除合同排除（待补表），留到下一次尾部封存时复查即可；若按状态词判断，
#   这样的域每次唤醒都会为几行新数据封一个新段并整份重写清单。
# 函数用途: 判断域记录的续点是否已覆盖到快照末尾。
def _covered(entry: dict) -> bool:
    highwater, end = entry.get("source_highwater"), entry.get("snapshot_end")
    return type(highwater) is int and type(end) is int and highwater >= end


# 函数用途: 返回时间戳所在的 UTC 年月（追平后跨月即封一次尾部）。
def _utc_month(timestamp: float) -> str:
    return time.strftime("%Y-%m", time.gmtime(timestamp))


# 函数用途: 返回轮转次序中的下一个域。
def _after(domain: str) -> str:
    return DOMAIN_ORDER[(DOMAIN_ORDER.index(domain) + 1) % len(DOMAIN_ORDER)]


# LLM: 片后按本片 CPU/墙钟比补足睡眠，使后台 CPU 份额不超过预算；预算取值 (0, 1]，1 表示不节流。
# 函数用途: 按 CPU 预算节流本片之后的等待时间，返回实际睡眠秒数。
def _pace(cpu: float, wall: float, cpu_budget: float) -> float:
    if cpu_budget <= 0 or cpu_budget >= 1:
        return 0.0
    needed = cpu / cpu_budget - wall
    if needed <= 0:
        return 0.0
    started = time.monotonic()
    time.sleep(needed)
    return time.monotonic() - started
