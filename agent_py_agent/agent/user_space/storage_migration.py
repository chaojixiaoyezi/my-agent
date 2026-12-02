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
from contextlib import contextmanager
from pathlib import Path

from ..common.json_io import (
    locked_json_path,
    read_json_object_report,
    write_json_file_atomic_unlocked,
)

# 清单相对 owner 根目录的位置；旧版本不读取该目录，回退后原布局保持有效。
MANIFEST_PARTS = ("data", "storage-migration", "manifest.json")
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
_STATE_LOCK = threading.Lock()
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


# 函数用途: 合并前台让步与预算观测计数。
def _merge_yield(observations: dict, *, arrival: bool, paused: bool, resumed: bool, cpu: float, wall: float,
                 cpu_budget: float) -> None:
    current = dict(observations.get("foreground_yield") or {})
    current["foreground_arrivals"] = int(current.get("foreground_arrivals") or 0) + int(arrival)
    current["paused_slices"] = int(current.get("paused_slices") or 0) + int(paused)
    current["background_resume_count"] = int(current.get("background_resume_count") or 0) + int(resumed)
    current["slices"] = int(current.get("slices") or 0) + 1
    current["cpu_seconds"] = float(current.get("cpu_seconds") or 0.0) + cpu
    current["wall_seconds"] = float(current.get("wall_seconds") or 0.0) + wall
    current["effective_cpu_budget"] = cpu_budget
    current["cpu_time_in_budget"] = (current["cpu_seconds"]
                                     <= cpu_budget * current["wall_seconds"] * (1 + _CPU_BUDGET_TOLERANCE_PERCENT / 100))
    observations["foreground_yield"] = current


# LLM: 一片只推进一个域；前台活动或源在两片之间被外部写入时本片让步，下一片再恢复。
# LLM: 域入口跑过的每一片之后游标都轮转到下一域；域错误与异常只记在本域，不推进其覆盖，其他域照常前进。
# LLM: 墙钟包含片后节流睡眠，CPU 只计本线程，故 cpu/wall 即实际后台 CPU 份额。
# 函数用途: 按预算推进一个 owner 的一片存储迁移并提交清单。
def run_storage_migration_slice(owner_root: Path, *, max_rows: int, max_bytes: int, slice_seconds: float,
                                cpu_budget: float, now: float | None = None) -> dict:
    owner_root = Path(owner_root)
    key = str(owner_root)
    started_wall = time.monotonic()
    started_cpu = time.thread_time()
    current = time.time() if now is None else now
    manifest = read_manifest(owner_root)
    domain = _next_domain(manifest)
    signature = _source_signature(owner_root, domain)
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

        # 函数用途: 记录本片因前台活动而暂停。
        def paused(data: dict) -> None:
            observations = data.setdefault("contract_observations", {})
            _merge_yield(observations, arrival=True, paused=True, resumed=False, cpu=pause_cpu, wall=pause_wall,
                         cpu_budget=cpu_budget)

        update_manifest(owner_root, paused)
        return {"domain": domain, "yielded": True, "reason": "foreground"}
    step = _resolve(domain)
    previous = dict(manifest["domains"].get(domain) or {})
    first_in_process = (key, domain) not in _STARTED
    budget = {"max_rows": max_rows, "max_bytes": max_bytes, "slice_seconds": slice_seconds, "cpu_budget": cpu_budget}
    if step is None:
        # 函数用途: 记录入口缺失的域，跳到下一域。
        def unavailable(data: dict) -> None:
            entry = dict(data["domains"].get(domain) or {"state": "detected"})
            entry["last_error"] = {"code": "STORAGE_MIGRATION_DOMAIN_UNAVAILABLE", "at": current}
            data["domains"][domain] = entry
            data["cursor"] = {"next_domain": _after(domain)}

        update_manifest(owner_root, unavailable)
        return {"domain": domain, "yielded": False, "error": "STORAGE_MIGRATION_DOMAIN_UNAVAILABLE"}
    yielded_inside = {"value": False}

    # 函数用途: 域入口在批次之间询问是否需要让步给前台。
    def should_yield() -> bool:
        if foreground_active():
            yielded_inside["value"] = True
        return yielded_inside["value"]

    error = None
    segments: list[dict] = []
    result: dict | None = None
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
    except StorageMigrationError as exc:
        error = {"code": exc.code, "message": exc.message[:300], "at": current}
    except Exception as exc:
        # 域入口或段核验抛出的异常同样只记在本域；不越出本片，免得游标停在这一域上反复失败。
        error = {"code": "STORAGE_MIGRATION_SLICE_FAILED", "message": f"{type(exc).__name__}: {exc}"[:300], "at": current}
    stepped_yield = bool(yielded_inside["value"] or (result or {}).get("yielded"))
    rows = result["rows"] if error is None and result is not None else 0
    snapshot, snapshot_error = None, None
    if domain == "scheduler" and not manifest.get("store_snapshot"):
        snapshot, snapshot_error = _store_snapshot(owner_root, current)
    with _STATE_LOCK:
        _STARTED.add((key, domain))
        _PAUSED[key] = stepped_yield
        _SOURCE_SIGNATURES[(key, domain)] = _source_signature(owner_root, domain)
    cpu = time.thread_time() - started_cpu
    # 节流睡眠计入本片墙钟，清单里的 cpu/wall 即实际后台份额。
    wall = time.monotonic() - started_wall + _pace(cpu, time.monotonic() - started_wall, cpu_budget)

    # 函数用途: 把本片结果、续跑回执与预算观测写入清单。
    def commit(data: dict) -> None:
        observations = data.setdefault("contract_observations", {})
        entry = dict(data["domains"].get(domain) or {})
        if error is not None or result is None:
            entry.setdefault("state", "detected")
            entry["last_error"] = error
        else:
            if first_in_process and entry.get("source_generation") == result["source_generation"] and int(entry.get("source_highwater") or 0) > 0:
                receipt = {"start_offset": int(entry["source_highwater"]), "source_generation": entry["source_generation"],
                           "at": current, "pid": os.getpid()}
                entry["last_resume"] = receipt
                resume = dict(observations.get("restart_resume") or {})
                resume["resumes"] = int(resume.get("resumes") or 0) + 1
                resume["last"] = {"domain": domain, **receipt}
                observations["restart_resume"] = resume
            entry = _merge_domain(entry, result, segments, now=current, budget=budget)
            if result.get("page_reclaim"):
                _merge_reclaim(observations, result["page_reclaim"])
        data["domains"][domain] = entry
        if snapshot is not None and not data.get("store_snapshot"):
            data["store_snapshot"] = snapshot
            data.pop("store_snapshot_error", None)
        elif snapshot_error is not None:
            data["store_snapshot_error"] = snapshot_error
        _merge_yield(observations, arrival=stepped_yield, paused=stepped_yield, resumed=was_paused and not stepped_yield,
                     cpu=cpu, wall=wall, cpu_budget=cpu_budget)
        # 严格轮转：受阻于未定行、长积压、让步或出错的域都不独占后续各片；续点在清单里，轮回本域时原地续跑。
        data["cursor"] = {"next_domain": _after(domain)}

    update_manifest(owner_root, commit)
    return {"domain": domain, "yielded": stepped_yield, "error": None if error is None else error["code"],
            "segments": len(segments), "rows": rows, "complete": error is None and bool((result or {}).get("complete"))}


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


# 函数用途: 取清单游标指向的下一个域，已核验且无新增的域仍轮转以便追尾。
def _next_domain(manifest: dict) -> str:
    candidate = (manifest.get("cursor") or {}).get("next_domain")
    return candidate if candidate in DOMAIN_ORDER else DOMAIN_ORDER[0]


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
