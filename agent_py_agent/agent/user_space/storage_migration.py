# 模块用途: owner 级存储迁移清单的唯一写者：按预算推进各域无损封存，独立核验封存段，并记录让步、续跑与页回收观测。
from __future__ import annotations

import hashlib
import importlib
import json
import math
import os
import re
import stat
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from ..common.json_io import (
    locked_json_path,
    read_json_object_report,
    write_json_file_atomic_unlocked,
    write_private_json_file_atomic_unlocked,
)
from ..common.nofollow_fs import (
    NoFollowPathError,
    open_private_lock_beneath_tightened,
    open_readonly_file_beneath,
    read_bytes_beneath,
    unlink_file_beneath,
    write_bytes_atomic_beneath,
)
from ..contracts.storage_lane_budget import cold_segment_bucket
from ..settings.defaults import DEFAULT_RETENTION_SCAN_SLICE_MS
from .owner_quota import (
    OwnerQuotaChange,
    OwnerQuotaLockContention,
    OwnerQuotaUnavailable,
    RetainedCopyHeadroom,
    owner_quota_enforcer_from_policy,
)

# 清单相对 owner 根目录的位置；旧版本不读取该目录，回退后原布局保持有效。
MANIFEST_PARTS = ("data", "storage-migration", "manifest.json")
# owner 级推进锁的逻辑路径（实际锁文件为同名 .lock）：Gateway 线程与 CLI 维护入口跨进程互斥，同一 owner 同时只有一个推进者。
_RUNNER_LOCK_PARTS = ("data", "storage-migration", "runner")
MANIFEST_SCHEMA = "storage_migration.v1"
# 检查点相对 owner 根目录的位置（与清单同目录）：轮转游标、追平基准、暂存进度与段、待删文件意图和空闲片小事实等高频变化的
#   小状态；不承载任何覆盖（覆盖只认清单），读不出时按空检查点处理，域入口从清单续点重做，热源仍在，无损。
CHECKPOINT_PARTS = ("data", "storage-migration", "checkpoint.json")
CHECKPOINT_SCHEMA = "storage_migration.checkpoint.v1"
# 各域推进次序：调度历史、运行库工具操作、审计日志、工具调用遥测。
DOMAIN_ORDER = ("scheduler", "runtime", "audit", "tools")
# 域入口惰性解析（"模块:函数"，相对 agent 包）；入口缺失时该域记为不可用，不影响其他域。
DOMAIN_BINDINGS: dict[str, str] = {
    "scheduler": "scheduler.history_archive:advance_scheduler_archive_slice",
    "runtime": "runtime_db.runtime_archive:prepare_runtime_archive_slice",
    "audit": "audit.migration_slices:advance_audit_archive_slice",
    "tools": "audit.migration_slices:advance_tools_archive_slice",
}
# 调度 store.json 升级前原像的取得入口（调度域在本版本首次写 store.json 之前留存）；清单只发布一次。
STORE_SNAPSHOT_BINDING = "scheduler.history_archive:store_preimage_record"
# 调度 store.json 及其升级前原像相对 owner 根的位置：两者都不存在时没有原像可取，空闲片据此（廉价 stat）不再为原像推进调度域。
STORE_SNAPSHOT_SOURCES = (("data", "scheduler", "store.json"), ("data", "scheduler", "store.preimage.json"))
# owner 留存策略相对 owner 根的位置（即 home_layout_v2 的 owner_retention_json）；冷运行段退役只读其 audit_days 与 legal hold。
RETENTION_POLICY_PARTS = ("retention.json",)
# 旧原件回收临界区只读有界的 owner 策略正文，防止异常大文件占住删除权限锁。
_LEGACY_SEGMENT_RETENTION_POLICY_MAX_BYTES = 1024 * 1024
# 冷段退役只针对运行域在 data/runtime/archive/<YYYY-MM>/ 下的封存段（user Decision 1）；其他域、其他目录一律不动。
RETIRE_ARCHIVE_PARTS = ("data", "runtime", "archive")
# 域源文件相对 owner 根的位置，只用于判断前台是否在两片之间写入（廉价 stat，不读内容）。
DOMAIN_SOURCES: dict[str, tuple[tuple[str, ...], ...]] = {
    "scheduler": (("data", "scheduler", "history.jsonl"),),
    "runtime": (("runtime.db",), ("runtime.db-wal",)),
    "audit": (("logs", "audit", "audit.jsonl"),),
    "tools": (("data", "telemetry", "tool_calls.jsonl"),),
}
_DATE_PART = re.compile(r"\d{4}-\d\d(?:-\d\d)?")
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
_DURABLE_FIELDS = ("state", "source_generation", "snapshot_end", "source_highwater", "verified_once", "domain_state",
                   "deferred_reason")
# 进程内前台活动计数（Gateway 请求/回合进入与退出时维护）。
_FOREGROUND = {"active": 0, "arrivals": 0}
# 正在处理谁的话：个人目录 → 几句。替他整理旧数据的后台看到有，就先停手。
_SPEAKING: Counter[Path | None] = Counter()
# 本进程内各 owner 空闲片所需的小事实（清单与检查点的文件身份、检查点内容、各域续点/快照末端/错误身份/发布序号/旧版追平基准、
#   原像是否已发布），按 LRU 封顶（上限取 background_owner_workers：后台同时服务的 owner 数）；从不缓存整份清单，
#   落选的 owner 下次只读自己的小检查点。
_OWNER_FACTS: OrderedDict[str, dict] = OrderedDict()
# 本进程内各 owner/域首个推进片记下的续跑回执（起点为当时清单已发布的续点），随该域下一次清单发布一并落盘。
_RESUME: dict[tuple[str, str], dict] = {}
# 域入口在第一批之前至多询问两次让步：运行域在待补表复查前、首个表批次前各问一次；调度域在首行前、审计与工具域在第二行前各问一次。
# 片内前两次让步询问一律不让步，未在片首暂停的片因此至少推进一批（运行域一个表批次，调度两行，审计/工具三行）。
_YIELD_CHECKS_BEFORE_FIRST_BATCH_COUNT = 2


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
        # 第一份清单等到真正落盘再算写好：断电后留个空清单，这个人的归档会一直停着。以后的更新沿用原来的整份替换。
        write = write_private_json_file_atomic_unlocked if current["revision"] == 1 else write_json_file_atomic_unlocked
        write(path, current)
    return current


# LLM: 编排器是清单唯一写者；文件身份与本进程最近读写时一致即复用缓存（只读使用），否则重读。
# 函数用途: 读取迁移清单，安静片命中缓存时不重新解析。
def _load_manifest(owner_root: Path) -> dict:
    key = str(owner_root)
    identity = _file_identity(manifest_path(owner_root))
    with _STATE_LOCK:
        cached = _MANIFEST_CACHE.get("entry")
    if identity is not None and cached is not None and cached[:2] == (key, identity):
        return cached[2]
    manifest = read_manifest(owner_root)
    if identity is not None:
        with _STATE_LOCK:
            _MANIFEST_CACHE["entry"] = (key, identity, manifest)
    return manifest


# 函数用途: 写入清单并把写入内容与其小事实记入缓存。
def _publish_manifest(owner_root: Path, mutate: Callable[[dict], None]) -> tuple[dict, dict]:
    written = update_manifest(owner_root, mutate)
    identity = _file_identity(manifest_path(owner_root))
    facts = _facts_of(written, identity)
    with _STATE_LOCK:
        _MANIFEST_CACHE["entry"] = (str(owner_root), identity, written)
    _remember_facts(str(owner_root), identity, facts)
    return written, facts


# 函数用途: 记下一片未发布清单的片的轮转游标（连同其依据：清单修订号与检查点身份）与观测增量，留待下一次清单发布时落盘。
def _note_quiet(key: str, basis: tuple, cursor: str, deltas: dict) -> None:
    with _STATE_LOCK:
        pending = _QUIET.setdefault(key, {"yield": {}})
        pending["cursor"] = cursor
        pending["basis"] = basis
        for name, value in deltas.items():
            pending["yield"][name] = pending["yield"].get(name, 0) + value


# 函数用途: 错误的稳定身份（码与说明，不含时间）；只在错误出现、变化或恢复时落盘。
def _error_identity(error: object) -> tuple | None:
    return (error.get("code"), error.get("message")) if isinstance(error, dict) else None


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
# 函数用途: 在执行区间内登记前台活动，退出时撤销；知道是谁的话就一并记下他的个人目录。
@contextmanager
def foreground_activity(owner_home: Path | None = None) -> Iterator[None]:
    note_foreground_start()
    with _STATE_LOCK:
        _SPEAKING[owner_home] += 1
    try:
        yield
    finally:
        with _STATE_LOCK:
            _SPEAKING[owner_home] -= 1
            if not _SPEAKING[owner_home]:
                del _SPEAKING[owner_home]
        note_foreground_end()


# 函数用途: 这个人现在有没有话正在处理。
def is_speaking(owner_home: Path) -> bool:
    with _STATE_LOCK:
        return owner_home in _SPEAKING


# 函数用途: 判断本进程当前是否有前台活动。
def foreground_active() -> bool:
    with _STATE_LOCK:
        return _FOREGROUND["active"] > 0



def idle_foreground_window() -> Callable[[], bool] | None:
    """只承认同一段零前台活动的窗口，短请求结束后旧窗口也不能恢复。"""
    with _STATE_LOCK:
        if _FOREGROUND["active"]:
            return None
        arrivals = _FOREGROUND["arrivals"]

    def still_idle() -> bool:
        with _STATE_LOCK:
            return _FOREGROUND["active"] == 0 and _FOREGROUND["arrivals"] == arrivals

    return still_idle


def legacy_segment_owner_allows_unlink(owner_root: Path) -> bool:
    """只接受同一规范 owner 已落盘、可读取的留存授权。"""
    from ..memory_store.retention_models import MemoryRetentionPolicy

    try:
        body = read_bytes_beneath(owner_root, RETENTION_POLICY_PARTS,
                                  max_bytes=_LEGACY_SEGMENT_RETENTION_POLICY_MAX_BYTES)
        policy = MemoryRetentionPolicy.from_payload(json.loads(body)) if body is not None else None
    except (OSError, TypeError, ValueError):
        return False
    return policy is not None and policy.maintenance_enabled and not policy.legal_hold


@contextmanager
def legacy_segment_unlink_guard(config, owner_root: Path | None, packed_at: float, *,
                                now: float | None = None) -> Iterator[bool]:
    """将已核实的段时间与当前删除授权复核到实际改名及删除提交。"""
    from ..settings.defaults import DEFAULT_LEGACY_SEGMENT_UNLINK_GRACE_DAYS
    from ..settings.live_switches import guard_published_live_value

    with ExitStack() as locks:
        if owner_root is not None:
            policy_path = owner_root.joinpath(*RETENTION_POLICY_PARTS)
            try:
                locks.enter_context(locked_json_path(
                    policy_path, blocking=False,
                    birth_commit=lambda _open: open_private_lock_beneath_tightened(
                        owner_root, (policy_path.name + ".lock",),
                    ),
                ))
            except OSError:
                yield False
                return
            if not legacy_segment_owner_allows_unlink(owner_root):
                yield False
                return
        if config is None:
            # 无部署绑定的扫尾调用沿已持有的段索引宽限期，仍须核验 owner 授权。
            yield True
            return
        days = locks.enter_context(guard_published_live_value(
            config, "legacy_segment_unlink_grace_days", default=DEFAULT_LEGACY_SEGMENT_UNLINK_GRACE_DAYS,
        ))
        current = time.time() if now is None else now
        yield (type(days) is int and days >= 0 and math.isfinite(packed_at)
               and packed_at <= current - days * _seal_day_seconds())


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


# 函数用途: 判断调度 store.json 或其原像是否存在（只 stat，不读内容）。
def _store_present(owner_root: Path) -> bool:
    for relative in STORE_SNAPSHOT_SOURCES:
        try:
            os.stat(Path(owner_root).joinpath(*relative), follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError:
            return True
        return True
    return False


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
# 函数用途: 独立核验一个封存段并返回规范化记录；可选按行回调，在同一次顺序读取中提取成员，并支持按字节/时间预算分片续跑。
def verify_segment(owner_root: Path, segment: object, *, on_line: Callable[[bytes], None] | None = None,
                   slice_state: dict | None = None, max_bytes: int | None = None,
                   deadline: float | None = None) -> dict:
    if not isinstance(segment, dict) or not isinstance(segment.get("relative_path"), str):
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_INVALID", "segment record shape")
    expected_bytes = segment.get("bytes") if type(segment.get("bytes")) is int else None
    record = _digest_owner_file(owner_root, segment["relative_path"], dated=True,
                                expected_bytes=expected_bytes, on_line=on_line,
                                slice_state=slice_state, max_bytes=max_bytes, deadline=deadline)
    if not record.get("complete", True):
        return record
    size, rows = record["bytes"], record["rows"]
    if segment.get("sha256") != record["sha256"] or segment.get("bytes", size) != size or segment.get("rows", rows) != rows:
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_MISMATCH", f"segment {record['relative_path']} does not match its receipt")
    for key in ("period", "first_offset", "end_offset", "source_generation"):
        if key in segment:
            record[key] = segment[key]
    return record


# 函数用途: 复核 owner 内一个普通文件（相对路径、不越界、非链接，可要求日期目录），返回摘要、字节数、行数与文件身份；支持分片续读。
def _digest_owner_file(owner_root: Path, relative_path: str, *, dated: bool,
                       expected_bytes: int | None = None,
                       on_line: Callable[[bytes], None] | None = None,
                       slice_state: dict | None = None,
                       max_bytes: int | None = None,
                       deadline: float | None = None) -> dict:
    root = Path(owner_root).resolve()
    relative = Path(relative_path)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_INVALID", "segment path escapes owner root")
    if dated and not any(_DATE_PART.fullmatch(part) for part in relative.parts[:-1]):
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_INVALID", "segment path lacks a date directory")
    path = root / relative
    try:
        info = os.lstat(path)
    except FileNotFoundError as exc:
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_MISSING", f"{type(exc).__name__}: {exc}") from exc
    except OSError as exc:
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_INVALID", f"{type(exc).__name__}: {exc}") from exc
    if not stat.S_ISREG(info.st_mode) or path.resolve().parent != path.parent.resolve() or not path.resolve().is_relative_to(root):
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_INVALID", "segment is not a regular file inside the owner root")
    if expected_bytes is not None and info.st_size != expected_bytes:
        kind = "short" if info.st_size < expected_bytes else "oversized"
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_MISMATCH",
                                    f"segment {relative.as_posix()} is {kind}: {info.st_size} != {expected_bytes}")
    file_identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    resumable = slice_state is not None or max_bytes is not None or deadline is not None
    state = slice_state if slice_state is not None else {}
    if state.get("file_identity") != file_identity:
        state.clear()
        state.update(file_identity=file_identity, offset=0, digest=hashlib.sha256(), rows=0, pending=bytearray())
    if resumable and ((max_bytes is not None and max_bytes <= 0)
                      or (deadline is not None and time.monotonic() >= deadline)):
        return {"relative_path": relative.as_posix(), "complete": False, "bytes": 0, "bytes_read": 0,
                "file_identity": file_identity}
    digest = state["digest"]
    pending = state["pending"]
    try:
        descriptor = open_readonly_file_beneath(root, tuple(relative.parts))
    except FileNotFoundError as exc:
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_MISSING", f"{type(exc).__name__}: {exc}") from exc
    except (NoFollowPathError, OSError) as exc:
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_INVALID", f"{type(exc).__name__}: {exc}") from exc
    bytes_this_call = 0
    with os.fdopen(descriptor, "rb") as handle:
        opened = os.fstat(handle.fileno())
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_MISMATCH",
                                        f"segment {relative.as_posix()} changed before verification")
        if state["offset"] > 0:
            handle.seek(state["offset"])
        while True:
            if expected_bytes is not None and state["offset"] >= expected_bytes:
                # 已到预期结尾：复核实际文件大小未增长再结束，避免截短/追加漏检。
                if os.fstat(handle.fileno()).st_size != expected_bytes:
                    raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_MISMATCH",
                                                f"segment {relative.as_posix()} changed during verification")
                break
            chunk_limit = _SEGMENT_READ_CHUNK_BYTES
            if max_bytes is not None:
                remaining = max_bytes - bytes_this_call
                if remaining <= 0:
                    return {"relative_path": relative.as_posix(), "complete": False, "bytes": bytes_this_call,
                            "bytes_read": bytes_this_call, "file_identity": file_identity}
                chunk_limit = min(chunk_limit, remaining)
            if deadline is not None and bytes_this_call > 0 and time.monotonic() >= deadline:
                return {"relative_path": relative.as_posix(), "complete": False, "bytes": bytes_this_call,
                        "bytes_read": bytes_this_call, "file_identity": file_identity}
            chunk = handle.read(chunk_limit)
            if not chunk:
                break
            bytes_this_call += len(chunk)
            state["offset"] += len(chunk)
            digest.update(chunk)
            state["rows"] += chunk.count(b"\n")
            if on_line is not None:
                pending.extend(chunk)
                start = 0
                while (newline := pending.find(b"\n", start)) != -1:
                    on_line(bytes(pending[start:newline]))
                    start = newline + 1
                if start:
                    del pending[:start]
        if on_line is not None and pending:
            raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_MISMATCH",
                                        f"segment {relative.as_posix()} ends with an incomplete line")
    return {"relative_path": relative.as_posix(), "sha256": digest.hexdigest(), "bytes": state["offset"],
            "rows": state["rows"], "bytes_read": bytes_this_call, "file_identity": file_identity, "complete": True}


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


def _unpublished_parts(segments: list, known: dict, generation: str) -> list:
    fresh = []
    seen = {}
    for segment in segments:
        path, digest = segment["relative_path"], segment["sha256"]
        prior = seen.get(path, known.get(path))
        if prior is None:
            fresh.append({**segment, "source_generation": generation})
            seen[path] = digest
        elif prior != digest:
            raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_CONFLICT",
                                        f"segment {path} was sealed with different content")
    return fresh


def materialize_retained_segments(owner_root: Path, result: dict, held: ExitStack, *, opened: list | None = None,
                                  before_write: Callable[[list], None] | None = None,
                                  cold_segment_max_bytes: int = 0,
                                  known: dict[str, str] | None = None) -> dict:
    """准入全部可延后的副本。主控把锁持到合并源片、删除临时名之后，直接调用只持到段落盘。"""
    prepared = result.pop("retained_segments", ())
    if not prepared:
        return result
    start = result.pop("copy_start")
    generation = result["source_generation"]
    fresh = _unpublished_parts([segment for segment, _ in prepared], known or {}, generation)
    targets = dict(zip((item["relative_path"] for item in fresh),
                       _stage_targets(opened or [], fresh, cold_segment_max_bytes), strict=True))
    changes = []
    size = 0
    for segment, data in prepared:
        relative = segment["relative_path"]
        source = owner_root / relative
        size += len(data)
        if opened is None:
            changes.append(OwnerQuotaChange(source, len(data)))
        elif relative in targets:
            # 源片经改名或追加后删除，锁内按两个实际文件的终态净差结算。
            target = owner_root / targets[relative]
            changes.extend((OwnerQuotaChange(source, None), OwnerQuotaChange(target, len(data), append=True)))
    gate = owner_quota_enforcer_from_policy(owner_root)
    try:
        admission = held.enter_context(gate.admission(blocking=False))
        # 原子替换时的暂存字节，以及主控合并时并存的源片和追加字节都在同一预留内。
        admission.check(changes, retained_copy=True, staging_bytes=size if opened is None else 2 * size)
    except RetainedCopyHeadroom as exc:
        deferred = {"reason": "retained_copy_headroom", "used_bytes": exc.projection.used_bytes,
                    "peak_bytes": exc.projection.projected_bytes, "max_bytes": exc.projection.max_bytes,
                    "copy_ceiling_bytes": exc.ceiling_bytes}
    except OwnerQuotaLockContention:
        deferred = {"reason": "owner_quota_busy"}
    except OwnerQuotaUnavailable as exc:
        deferred = {"reason": exc.reason_code or "owner_quota_unavailable", "detail": str(exc)}
    else:
        missing = []
        for segment, data in prepared:
            if os.path.lexists(owner_root / segment["relative_path"]):
                verify_segment(owner_root, segment)
            else:
                missing.append((segment, data))
        if before_write is not None:
            before_write([segment for segment, _ in prepared])
        for segment, data in missing:
            write_bytes_atomic_beneath(owner_root, tuple(segment["relative_path"].split("/")), data)
        result["new_segments"].extend(segment for segment, _ in prepared)
        return result
    result.update(start, rows=0, bytes=0, complete=False, deferred={**deferred, "effect_outcome": "not_started"})
    return result


# LLM: 同代内高水位单调；换代只撤销未核验覆盖，已核验封存段保留（其中记录内容不变，按身份去重仍一致）。段目录另行处理：
#   本片新段先进检查点的暂存块，发布时才（合并后）进清单。
# 函数用途: 由一片已核验的推进结果算出域的新进度（状态、代次、快照末端、续点、域自有状态）。
def _merge_progress(base: dict, result: dict) -> dict:
    same_generation = base.get("source_generation") == result["source_generation"]
    if same_generation and result["source_highwater"] < int(base.get("source_highwater") or 0):
        raise StorageMigrationError("STORAGE_MIGRATION_STEP_INVALID", "highwater moved backwards within a generation")
    verified_once = bool(base.get("verified_once"))
    if bool(result.get("complete")) and result["source_highwater"] == result["snapshot_end"]:
        state, verified_once = "verified", True
    else:
        state = "catching_up" if verified_once else "copying"
    progress = {"state": state, "source_generation": result["source_generation"], "snapshot_end": result["snapshot_end"],
                "source_highwater": result["source_highwater"], "verified_once": verified_once}
    # 域自有状态（如高水位之下尚未封存的行）与覆盖同次发布；回执未带时沿用上一版。
    if "domain_state" in result:
        progress["domain_state"] = result["domain_state"]
    elif "domain_state" in base:
        progress["domain_state"] = base["domain_state"]
    progress["deferred_reason"] = (result.get("deferred") or {}).get("reason")
    return progress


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
                                cpu_budget: float, now: float | None = None,
                                cold_segment_period: str | None = None, cold_segment_max_bytes: int = 0) -> dict:
    if cold_segment_period not in (None, "day", "week"):
        raise ValueError("cold_segment_period 必须为 day 或 week")
    if type(cold_segment_max_bytes) is not int or cold_segment_max_bytes < 0:
        raise ValueError("cold_segment_max_bytes 必须为非负整数")
    owner_root = Path(owner_root)
    with ExitStack() as held:
        try:
            held.enter_context(locked_json_path(owner_root.joinpath(*_RUNNER_LOCK_PARTS), blocking=False))
        except BlockingIOError:
            # 另一推进者（别的进程或线程）正在推进本 owner：本片让出，不读不写清单，也不计让步观测。
            return {"domain": None, "yielded": False, "error": None, "segments": 0, "rows": 0, "complete": False,
                    "reason": "busy"}
        return _run_storage_migration_slice_locked(owner_root, max_rows=max_rows, max_bytes=max_bytes,
                                                   slice_seconds=slice_seconds, cpu_budget=cpu_budget, now=now,
                                                   cold_segment_period=cold_segment_period,
                                                   cold_segment_max_bytes=cold_segment_max_bytes)


# LLM: Gateway 线程与 CLI 维护入口共用同一份片预算：条数/字节/毫秒沿维护分片键，CPU 份额取 storage_migration_cpu_budget_percent；
#   份额为 0 即关闭迁移（返回 None），调用方据此不推进。
# 函数用途: 按已加载配置给出一片迁移的预算参数。
def storage_migration_slice_budget(config: object) -> dict | None:
    cpu_budget = max(0, min(100, int(getattr(config, "storage_migration_cpu_budget_percent", 0) or 0))) / 100.0
    if cpu_budget <= 0:
        return None
    return {"max_rows": max(1, int(getattr(config, "retention_scan_slice_entries", 1) or 1)),
            "max_bytes": max(1024, int(getattr(config, "retention_scan_slice_bytes", 1024) or 1024)),
            "slice_seconds": max(1, int(getattr(config, "retention_scan_slice_ms", DEFAULT_RETENTION_SCAN_SLICE_MS) or 1)) / 1000.0,
            "cpu_budget": cpu_budget,
            "cold_segment_period": getattr(config, "cold_segment_period", None),
            "cold_segment_max_bytes": getattr(config, "cold_segment_max_bytes", 0)}


# LLM: 持 owner 级推进锁时才进入（清单与检查点的唯一写者）。空闲片只看清单与检查点的文件身份和进程内小事实，不读整份清单。
#   推进片的新段先独立核验、记入检查点的暂存块，清单不动；暂存字节够一片字节预算、追平、换代、错误恢复、页回收或原像发布时
#   才发布：同代同目录的暂存段合并成一个大段（先落盘并核验合并段，再写清单，最后删除被吸收的小段），所以段数与清单重写次数
#   随“数据量/字节预算 + 月份”增长，不随片数增长。暂存期间清单续点停在上一次发布处：保留期删除只认清单续点，暂存的行仍在热源里。
# 函数用途: 推进本 owner 一片迁移，按需暂存进度或发布清单。
def _run_storage_migration_slice_locked(owner_root: Path, *, max_rows: int, max_bytes: int, slice_seconds: float,
                                        cpu_budget: float, now: float | None,
                                        cold_segment_period: str | None, cold_segment_max_bytes: int) -> dict:
    if cold_segment_max_bytes:
        max_bytes = min(max_bytes, cold_segment_max_bytes)
    key = str(owner_root)
    started_wall = time.monotonic()
    started_cpu = time.thread_time()
    current = time.time() if now is None else now
    checkpoint, checkpoint_identity = _load_checkpoint(owner_root)
    if checkpoint.get("unlink"):
        checkpoint, checkpoint_identity = _settle_unlinks(owner_root, checkpoint, checkpoint_identity)
    facts = _owner_facts(owner_root, checkpoint)
    basis = (facts.get("revision"), checkpoint_identity)
    with _STATE_LOCK:
        pending = _QUIET.get(key)
        pending_cursor = pending.get("cursor") if pending and pending.get("basis") == basis else None
    # 检查点游标只在它基于当前清单修订写下时有效；清单之后又被改写（别的写者）时以清单游标为准。
    saved_cursor = checkpoint.get("cursor") if checkpoint.get("revision") == facts.get("revision") else None
    domain = _pick_domain((pending_cursor, saved_cursor, facts.get("cursor")))
    calendar_period = cold_segment_period if domain in {"runtime", "scheduler"} else None
    calendar_key = _utc_month(current) if calendar_period is None else cold_segment_bucket(calendar_period, current)
    signature = _source_signature(owner_root, domain)
    small = facts["domains"].get(domain) or {}
    saved = (checkpoint.get("domains") or {}).get(domain) or {}
    staged_view = _valid_staged(saved, small)
    durable_baseline = saved["caught_up"] if "caught_up" in saved else small.get("caught_up")
    preimage_pending = domain == "scheduler" and not facts.get("store_snapshot") and _store_present(owner_root)
    covered_and_clean = _covered(staged_view["progress"] if staged_view else small) and small.get("error") is None
    backfill_due = False
    runtime_legacy_missing: dict[str, str] = {}
    if domain == "runtime" and covered_and_clean:
        backfill_due, runtime_legacy_missing, checkpoint, checkpoint_identity = _check_runtime_backfill_due(
            owner_root, checkpoint, checkpoint_identity, facts, small, max_bytes=max_bytes,
            deadline=started_wall + slice_seconds,
        )
    if (covered_and_clean
            and not preimage_pending
            and not backfill_due
            and not _catch_up_due(key, domain, signature, calendar_key, max_bytes, durable_baseline)):
        # 已追平且尾部不足一片：新行仍在热源里（无损），本片不调用域入口、不封段、不读不写清单，也无需让步。
        retired, retire_error = 0, None
        retirement_deferred = domain == "runtime" and foreground_active()
        if domain == "runtime" and not retirement_deferred:
            retired, retire_error = _retire_runtime_if_due(owner_root, key, checkpoint, small, current, max_bytes)
            if retired:
                return {"domain": domain, "yielded": False, "error": retire_error, "segments": 0, "rows": 0,
                        "complete": True, "retired": retired}
            checkpoint, checkpoint_identity = _load_checkpoint(owner_root)  # 退役判定可能刚写过检查点（缓存命中，只 stat）
        if facts.get("manifest") is not None and (checkpoint.get("facts") or {}).get("manifest") != facts["manifest"]:
            # 小事实来自整份清单的一次读取（旧版清单或检查点落后）：落进检查点，之后的进程空闲片也不必再读整份清单。
            checkpoint_identity = _write_checkpoint(owner_root, {**checkpoint, "facts": facts})
        _note_quiet(key, (facts.get("revision"), checkpoint_identity), _after(domain), {})
        # 退役时段的封存时刻观测失败（可恢复）时回执带错误码；轮转照常，下次到访重试。
        receipt = {"domain": domain, "yielded": False, "error": retire_error, "segments": 0, "rows": 0, "complete": True}
        if retirement_deferred:
            # 归档已追平不代表退役已执行；车道据此保留重试，不重放已完成的归档。
            receipt["reason"] = "retirement_deferred"
        return receipt
    manifest = _load_manifest(owner_root)
    previous = dict(manifest["domains"].get(domain) or {})
    staged = _valid_staged(saved, previous)
    stale = _stale_open(domain, saved, staged, previous)
    effective = {**previous, **staged["progress"]} if staged else previous
    if domain == "runtime" and runtime_legacy_missing:
        domain_state = dict(effective.get("domain_state") or {"pending_rowids": []})
        merged_missing = {**runtime_legacy_missing, **(domain_state.get("missing_blobs") or {})}
        if merged_missing:
            domain_state["missing_blobs"] = merged_missing
        effective = {**effective, "domain_state": domain_state}
    opened = [dict(item) for item in staged["open"]] if staged else []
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
        _note_quiet(key, basis, domain, {"arrivals": 1, "paused": 1, "slices": 1, "cpu": pause_cpu, "wall": pause_wall})
        return {"domain": domain, "yielded": True, "reason": "foreground"}
    step = _resolve(domain)
    first_in_process = (key, domain) not in _STARTED
    budget = {"max_rows": max_rows, "max_bytes": max_bytes, "slice_seconds": slice_seconds, "cpu_budget": cpu_budget}
    if step is None:
        missing = {"code": "STORAGE_MIGRATION_DOMAIN_UNAVAILABLE", "message": "", "at": current}
        if _error_identity(previous.get("last_error")) == _error_identity(missing):
            _note_quiet(key, basis, _after(domain), {})
        else:
            # 函数用途: 记录入口缺失的域，跳到下一域。
            def unavailable(data: dict) -> None:
                entry = dict(data["domains"].get(domain) or {"state": "detected"})
                entry["last_error"] = missing
                data["domains"][domain] = entry
                _fold_quiet(data, key, {}, cpu_budget)
                data["cursor"] = {"next_domain": _after(domain)}

            _, published_facts = _publish_manifest(owner_root, unavailable)
            _checkpoint_after_publish(owner_root, key, checkpoint, published_facts, domain, {},
                                      list(checkpoint.get("unlink") or []))
        return {"domain": domain, "yielded": False, "error": "STORAGE_MIGRATION_DOMAIN_UNAVAILABLE", "segments": 0,
                "rows": 0, "complete": False}
    checks = {"count": 0, "value": False}
    with _STATE_LOCK:
        arrivals_before = _FOREGROUND["arrivals"]

    # LLM: 片内让步按边沿触发：只有本片开始之后又有新的前台到达才让步。请求工作者在整个请求期间（包括停泊）都持有前台标记，
    #   计数是进程级的；已在进行的请求由片首的暂停照顾（连续两片至多暂停一片）。前台到达持续不断时（每秒成百次），若片内第一次
    #   询问就让步，运行域与调度域每片都停在第一批之前、零进展；所以片内前两次询问一律不让步（见常量说明），之后照常按边沿让步。
    # 函数用途: 域入口在批次之间询问是否需要让步给本片开始后新到的前台。
    def should_yield() -> bool:
        with _STATE_LOCK:
            checks["count"] += 1
            if not checks["value"] and checks["count"] > _YIELD_CHECKS_BEFORE_FIRST_BATCH_COUNT:
                checks["value"] = _FOREGROUND["arrivals"] != arrivals_before
            return checks["value"]

    error = None
    new_parts: list[dict] = []
    adopting: list[dict] = []
    result: dict | None = None
    progress: dict | None = None

    def record_intents(parts: list, *, raw: bool = False) -> None:
        nonlocal adopting, checkpoint_identity
        existing = {item["path"] for item in opened}
        targets = _stage_targets(opened, parts, cold_segment_max_bytes)
        paths = list(dict.fromkeys(path for path in targets if path not in existing))
        if raw:
            paths.extend(part["relative_path"] for part in parts)
        adopting = [{"domain": domain, "path": path, "seq": None} for path in paths]
        if adopting:
            # 先记新片与打开段名；进程在第一次落盘之后退出，也能先清掉未发布副本再重试配额。
            checkpoint_identity = _write_checkpoint(owner_root, {
                **checkpoint, "unlink": _with_intents(checkpoint.get("unlink"), [*stale, *adopting])})

    try:
        step_state, step_max_bytes = effective, max_bytes
        if cold_segment_period is not None or cold_segment_max_bytes:
            # 配置只参与本片分段，_merge_progress 仍只采集原域续点与证据。
            step_state = {**effective, "cold_segment_period": cold_segment_period,
                          "cold_segment_max_bytes": cold_segment_max_bytes}
            if domain == "runtime" and opened:
                # 上一片超时只暂存了部分正文；补足这一片，而不是再读取整片后合并。
                step_max_bytes = max(1, max_bytes - sum(item["bytes"] for item in opened))
        result = _checked_result(step(owner_root, state=step_state, max_rows=max_rows, max_bytes=step_max_bytes,
                                      deadline=time.monotonic() + slice_seconds, should_yield=should_yield))
        known = {}
        if result.get("new_segments") or result.get("retained_segments"):
            known = {item.get("relative_path"): item.get("sha256") for item in previous.get("sealed_segments", [])}
        def before_write(segments: list) -> None:
            record_intents(_unpublished_parts(segments, known, result["source_generation"]), raw=True)

        with ExitStack() as publication:
            result = materialize_retained_segments(
                owner_root, result, publication, opened=opened, before_write=before_write,
                cold_segment_max_bytes=cold_segment_max_bytes, known=known,
            )
            segments = [verify_segment(owner_root, item) for item in result.get("new_segments", [])]
            new_parts = _unpublished_parts(segments, known, result["source_generation"])
            progress = _merge_progress(effective, result)
            if not adopting:
                record_intents(new_parts)
            targets = _stage_targets(opened, new_parts, cold_segment_max_bytes)
            opened_by_path = {item["path"]: item for item in opened}
            for staged_part in zip(new_parts, targets, strict=True):
                _stage_part(owner_root, opened_by_path, staged_part)
            opened = list(opened_by_path.values())
    except StorageMigrationError as exc:
        error = {"code": exc.code, "message": exc.message[:300], "at": current}
    except Exception as exc:
        # 域入口、段核验或暂存抛出的异常同样只记在本域（检查点不动，域入口下片从原续点重做）；不越出本片。
        error = {"code": "STORAGE_MIGRATION_SLICE_FAILED", "message": f"{type(exc).__name__}: {exc}"[:300], "at": current}
    stepped_yield = bool(checks["value"] or (result or {}).get("yielded"))
    rows = result["rows"] if error is None and result is not None else 0
    snapshot, snapshot_error = None, None
    if preimage_pending:
        snapshot, snapshot_error = _store_snapshot(owner_root, current)
    settled_signature = _source_signature(owner_root, domain)
    # 页回收只在运行域入口里做，每片至多一片页数：入口报告本片之后仍有空闲页待回收（回收未完、库忙延期，或让步、到时而没做
    #   回收时库里仍有空闲页）时本域不算追平，下次到访照常推进，直到一片回收完为止；否则保留期删掉的大量旧行腾出的页要等跨月才再回收。
    reclaim_pending = error is None and (result or {}).get("reclaim_pending") is True
    with _STATE_LOCK:
        _STARTED.add((key, domain))
        _PAUSED[key] = stepped_yield
        _SOURCE_SIGNATURES[(key, domain)] = settled_signature
        if (error is None and first_in_process and previous.get("source_generation") == result["source_generation"]
                and int(previous.get("source_highwater") or 0) > 0 and (rows or previous.get("state") != "verified")):
            # 续跑回执的起点是本进程开始时清单已发布的续点；随本域下一次清单发布落盘（不为它单独发布、不多封小段）。
            _RESUME[(key, domain)] = {"start_offset": int(previous["source_highwater"]),
                                      "source_generation": previous["source_generation"], "at": current, "pid": os.getpid()}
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
    publish = False
    records: list[dict] = []
    checkpoint_updates: dict = {}
    unlink = _with_intents(checkpoint.get("unlink"), stale)
    if error is None:
        changed = bool(opened) or any(previous.get(name) != progress.get(name) for name in _DURABLE_FIELDS)
        # 换代（相对暂存或清单的代次）立即发布：旧代暂存段里的行可能已不在热源里，不能留在未发布的暂存里。
        generation_changed = bool(effective.get("source_generation")) and (
            effective.get("source_generation") != progress["source_generation"])
        due = sum(int(item.get("bytes") or 0) for item in opened) >= max_bytes
        publish = ((changed and (_covered(progress) or generation_changed or due))
                   or (result.get("deferred") and facts.get("manifest") is None)
                   or previous.get("last_error") is not None or reclaimed or snapshot_changed)
        if publish:
            try:
                records = [_seal_open(owner_root, item, current) for item in opened]
            except StorageMigrationError as exc:
                # 暂存段被改动或丢失：撤销暂存并删掉未发布的暂存段（清单续点未动，热源仍有这些行），下片从清单续点重做。
                error = {"code": exc.code, "message": exc.message[:300], "at": current}
                checkpoint_updates = {"staged": None, "caught_up": None}
                unlink += [{"domain": domain, "path": item["path"], "seq": None} for item in opened]
            except Exception as exc:
                # 读写故障（如 EIO）：保留暂存，下次到访重试发布。
                error = {"code": "STORAGE_MIGRATION_SLICE_FAILED", "message": f"{type(exc).__name__}: {exc}"[:300],
                         "at": current}
    caught_up = error is None and _covered(progress) and not reclaim_pending
    period_field = "month" if calendar_period is None else "period"
    baseline = ({"signature": [None if part is None else list(part) for part in settled_signature],
                 period_field: calendar_key} if caught_up else None)
    with _STATE_LOCK:
        if caught_up:
            _CAUGHT_UP[(key, domain)] = (settled_signature, calendar_key)
        else:
            _CAUGHT_UP.pop((key, domain), None)
    receipt = {"domain": domain, "yielded": stepped_yield, "error": None if error is None else error["code"],
               "segments": len(new_parts) if error is None else 0, "rows": rows,
               "complete": error is None and bool(result.get("complete"))}
    if error is None and result.get("deferred"):
        receipt.update(result["deferred"], source_generation=progress["source_generation"],
                       source_highwater=progress["source_highwater"], snapshot_end=progress["snapshot_end"])
    if error is not None:
        # 出错的片不记录本片新开的打开段：保留它们的删除意图，下片收尾时删掉。
        unlink = _with_intents(unlink, adopting)
        entry = {**previous, "state": previous.get("state", "detected"), "last_error": error}
        resume = None
        if not (_error_identity(previous.get("last_error")) != _error_identity(error) or snapshot_changed):
            if checkpoint_updates:
                checkpoint_identity = _write_checkpoint(owner_root, {
                    **_with_domain(checkpoint, domain, checkpoint_updates), "unlink": unlink, "facts": facts})
            _note_quiet(key, (facts.get("revision"), checkpoint_identity), _after(domain), deltas)
            return receipt
    elif publish:
        seq = int(previous.get("publish_seq") or 0) + 1
        with _STATE_LOCK:
            resume = _RESUME.pop((key, domain), None)
        entry = {name: value for name, value in previous.items() if name != "caught_up"}
        entry.update(progress, sealed_segments=[*previous.get("sealed_segments", []), *records], last_error=None,
                     effective_budget=budget, updated_at=current, publish_seq=seq)
        if resume is not None:
            entry["last_resume"] = resume
        checkpoint_updates = {"staged": None, "caught_up": baseline, "legacy_missing_blobs": None}
    else:
        staged_changed = bool(new_parts) or any(effective.get(name) != progress.get(name) for name in _DURABLE_FIELDS)
        if staged_changed or durable_baseline != baseline or stale:
            block = ({"base_seq": int(previous.get("publish_seq") or 0), "base": _staged_base(previous),
                      "progress": progress, "open": opened} if changed else None)
            checkpoint_identity = _write_checkpoint(owner_root, {
                **_with_domain(checkpoint, domain, {"staged": block, "caught_up": baseline}), "cursor": _after(domain),
                "revision": facts.get("revision"), "facts": facts, "unlink": unlink})
        _note_quiet(key, (facts.get("revision"), checkpoint_identity), _after(domain), deltas)
        return receipt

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

    written, published_facts = _publish_manifest(owner_root, commit)
    _checkpoint_after_publish(owner_root, key, checkpoint, published_facts, domain, checkpoint_updates, unlink)
    if records:
        _drop_stale_parts(owner_root, records, written["domains"][domain].get("sealed_segments", []))
    return receipt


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


# 函数用途: 取下一个域：依次取进程内游标、检查点游标、清单游标中第一个有效的；已核验的域仍轮转以便追尾。
def _pick_domain(candidates: tuple[object, ...]) -> str:
    for candidate in candidates:
        if candidate in DOMAIN_ORDER:
            return candidate
    return DOMAIN_ORDER[0]


# LLM: 追平后的域：主源（各域第一个文件）出现/消失、不可读、被替换（设备/inode 变）或截短立即推进（新代次）；否则尾部增长
#   达一片字节预算或跨配置的 UTC 期间才推进。附属文件（运行库的 -wal）只计字节增长、缺失按 0：SQLite 在最后一个连接关闭时删掉
#   WAL、下次写入再建新 inode，前台连接空闲关闭的节拍会让它每轮来去一次，不能当作源被替换。
#   本进程首次见到该域时推进一次以建立基准。以后若给这些热源加轮转/截短，必须先封存尾部再轮转。
# 函数用途: 判断已追平的域是否到了再推进的时候。
def _catch_up_due(key: str, domain: str, signature: tuple, calendar_key: str, threshold_bytes: int,
                  durable: object = None) -> bool:
    with _STATE_LOCK:
        baseline = _CAUGHT_UP.get((key, domain))
    if baseline is None:
        baseline = _durable_baseline(durable)
    if baseline is None:
        return True
    caught_signature, period = baseline
    if period != calendar_key or len(caught_signature) != len(signature):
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


# 函数用途: 读取 UTC 期间追平基准，既有月基准仍可回读。
def _durable_baseline(record: object) -> tuple | None:
    if not isinstance(record, dict):
        return None
    signature, period = record.get("signature"), record.get("period", record.get("month"))
    if not isinstance(signature, list) or not isinstance(period, str):
        return None
    parts = []
    for part in signature:
        if part is not None and not isinstance(part, list):
            return None
        parts.append(None if part is None else tuple(part))
    return tuple(parts), period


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
    return type(highwater) is int and type(end) is int and highwater >= end and not entry.get("deferred_reason")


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


# 函数用途: 返回 owner 根下的迁移检查点路径。
def checkpoint_path(owner_root: Path) -> Path:
    return Path(owner_root).joinpath(*CHECKPOINT_PARTS)


# 函数用途: 取一个文件的身份（设备、inode、大小、修改时间）；不存在时为 None。
def _file_identity(path: Path) -> tuple | None:
    try:
        info = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


# 函数用途: 返回小事实缓存的 owner 上限（background_owner_workers 出厂值，至少 1），首次使用时取一次。
def _owner_facts_limit() -> int:
    limit = _OWNER_FACTS_LIMIT.get("entries")
    if not limit:
        from ..settings.defaults import default_config_int

        limit = _OWNER_FACTS_LIMIT["entries"] = max(1, int(default_config_int("background_owner_workers") or 1))
    return limit


# 小事实缓存的 owner 上限（首次使用时由 background_owner_workers 填入）。
_OWNER_FACTS_LIMIT: dict[str, int] = {}


# 函数用途: 取（必要时新建）某 owner 的小事实缓存项并按 LRU 淘汰超出上限的最久未用项；调用方持 _STATE_LOCK。
def _owner_entry(key: str, limit: int) -> dict:
    entry = _OWNER_FACTS.get(key)
    if entry is None:
        entry = _OWNER_FACTS[key] = {}
    _OWNER_FACTS.move_to_end(key)
    while len(_OWNER_FACTS) > limit:
        _OWNER_FACTS.popitem(last=False)
    return entry


# LLM: 检查点只是可重建的辅助状态：读不出、结构不对时按空检查点处理（暂存进度丢失只会让域入口从清单续点重做）。
# 函数用途: 读取迁移检查点（按文件身份缓存），返回 (检查点, 文件身份)。
def _load_checkpoint(owner_root: Path) -> tuple[dict, tuple | None]:
    key = str(owner_root)
    path = checkpoint_path(owner_root)
    identity = _file_identity(path)
    with _STATE_LOCK:
        entry = _OWNER_FACTS.get(key)
        if entry is not None and "checkpoint" in entry and entry.get("checkpoint_identity") == identity:
            return entry["checkpoint"], identity
    checkpoint: dict = {}
    if identity is not None:
        try:
            report = read_json_object_report(path, context="storage_migration.read_checkpoint")
        except OSError:
            report = None
        if report is not None and report.load_error is None and report.payload.get("schema") == CHECKPOINT_SCHEMA:
            checkpoint = report.payload
    limit = _owner_facts_limit()
    with _STATE_LOCK:
        _owner_entry(key, limit).update(checkpoint=checkpoint, checkpoint_identity=identity)
    return checkpoint, identity


# 函数用途: 原子写入迁移检查点并更新缓存，返回新文件身份；调用方持 owner 级推进锁。
def _write_checkpoint(owner_root: Path, checkpoint: dict) -> tuple | None:
    path = checkpoint_path(owner_root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = {**checkpoint, "schema": CHECKPOINT_SCHEMA}
    write_json_file_atomic_unlocked(path, payload)
    identity = _file_identity(path)
    limit = _owner_facts_limit()
    with _STATE_LOCK:
        _owner_entry(str(owner_root), limit).update(checkpoint=payload, checkpoint_identity=identity)
    return identity


# 函数用途: 复制检查点并更新某域的条目（staged/legacy_missing_blobs 为 None 即清除）。
def _with_domain(checkpoint: dict, domain: str, updates: dict) -> dict:
    copied = json.loads(json.dumps(checkpoint))
    entry = copied.setdefault("domains", {}).setdefault(domain, {})
    for name, value in updates.items():
        if name in ("staged", "legacy_missing_blobs") and value is None:
            entry.pop(name, None)
        else:
            entry[name] = value
    return copied


# 函数用途: 检查运行域是否需要为先前记录 missing:true 且现已恢复的热外置正文执行补封。
def _check_runtime_backfill_due(owner_root: Path, checkpoint: dict, checkpoint_identity: tuple | None,
                                facts: dict, small: dict, *, max_bytes: int,
                                deadline: float) -> tuple[bool, dict[str, str], dict, tuple | None]:
    from ..runtime_db.runtime_archive import (
        has_restorable_missing_blobs,
        scan_legacy_missing_blobs_slice,
    )

    known_missing = dict(small.get("missing_blobs") or {})
    saved_runtime = (checkpoint.get("domains") or {}).get("runtime") or {}
    scan_state = saved_runtime.get("missing_scan")
    manifest_id = facts.get("manifest")
    revision = facts.get("revision")
    legacy_missing = dict(saved_runtime.get("legacy_missing_blobs") or {})
    if (not isinstance(scan_state, dict) or scan_state.get("rev") != revision
            or scan_state.get("manifest") != manifest_id or not scan_state.get("done")):
        updated_scan, found_legacy = scan_legacy_missing_blobs_slice(
            owner_root, scan_state=scan_state, revision=revision, manifest_id=manifest_id,
            max_bytes=max_bytes, deadline=deadline,
        )
        legacy_missing = found_legacy
        updates = {"missing_scan": updated_scan, "legacy_missing_blobs": found_legacy if found_legacy else None}
        checkpoint = _with_domain(checkpoint, "runtime", updates)
        checkpoint_identity = _write_checkpoint(owner_root, checkpoint)
    combined = {**legacy_missing, **known_missing}
    due = bool(combined) and has_restorable_missing_blobs(owner_root, combined)
    return due, legacy_missing, checkpoint, checkpoint_identity


# 函数用途: 清单发布之后同步检查点：本域条目更新、待删意图、轮转游标与新清单的小事实，并把游标记进进程内检查点。
def _checkpoint_after_publish(owner_root: Path, key: str, checkpoint: dict, facts: dict, domain: str,
                              updates: dict, unlink: list) -> None:
    revision = facts.get("revision")
    post = _with_domain(checkpoint, domain, updates)
    post.update(unlink=unlink, cursor=_after(domain), revision=revision, facts=facts)
    identity = _write_checkpoint(owner_root, post)
    _note_quiet(key, (revision, identity), _after(domain), {})


# 函数用途: 从一份清单提取空闲片需要的小事实（不含段目录）。
def _facts_of(manifest: dict, identity: tuple | None) -> dict:
    domains = {}
    for name, record in (manifest.get("domains") or {}).items():
        if isinstance(record, dict):
            error = _error_identity(record.get("last_error"))
            domains[name] = {"source_highwater": record.get("source_highwater"), "snapshot_end": record.get("snapshot_end"),
                             "source_generation": record.get("source_generation"),
                             "deferred_reason": record.get("deferred_reason"),
                             "error": None if error is None else list(error), "caught_up": record.get("caught_up"),
                             "publish_seq": int(record.get("publish_seq") or 0)}
            if name == "runtime":
                floors = [floor for floor in map(_seal_floor, record.get("sealed_segments", [])) if floor is not None]
                domains[name]["retire_from"] = min(floors) if floors else None
                ds = record.get("domain_state")
                missing = ds.get("missing_blobs") if isinstance(ds, dict) else None
                if isinstance(missing, dict) and missing:
                    domains[name]["missing_blobs"] = dict(missing)
    return {"manifest": None if identity is None else list(identity), "revision": manifest.get("revision"),
            "store_snapshot": bool(manifest.get("store_snapshot")),
            "cursor": (manifest.get("cursor") or {}).get("next_domain"), "domains": domains}


# 函数用途: 记下某 owner 当前清单身份对应的小事实。
def _remember_facts(key: str, identity: tuple | None, facts: dict) -> None:
    limit = _owner_facts_limit()
    with _STATE_LOCK:
        _owner_entry(key, limit).update(manifest=identity, facts=facts)


# LLM: Astra-1 多 owner 空载：只按清单文件身份校验小事实；进程内缓存（LRU）命中即不读文件，落选时取检查点里同一身份的
#   小事实，二者都不对上（旧版清单、外部改动、崩溃后）才整份读一次清单。
# 函数用途: 返回某 owner 空闲片判断所需的小事实。
def _owner_facts(owner_root: Path, checkpoint: dict) -> dict:
    key = str(owner_root)
    identity = _file_identity(manifest_path(owner_root))
    with _STATE_LOCK:
        entry = _OWNER_FACTS.get(key)
        cached = entry.get("facts") if entry is not None and entry.get("manifest") == identity else None
    if cached is not None:
        return cached
    stored = checkpoint.get("facts")
    if identity is None:
        facts = _facts_of(_skeleton(), None)
    elif (isinstance(stored, dict) and stored.get("manifest") == list(identity)
          and isinstance(stored.get("domains"), dict)):
        facts = stored
    else:
        facts = _facts_of(_load_manifest(owner_root), identity)
    _remember_facts(key, identity, facts)
    return facts


def watch_archive_sources(owner, proof):
    """同一轮四个域的输入与持久续点都须保持不变，不能把并发出版的另一代当成本轮结果。"""
    for group in (*DOMAIN_SOURCES.values(), STORE_SNAPSHOT_SOURCES,
                  (RETENTION_POLICY_PARTS, MANIFEST_PARTS, CHECKPOINT_PARTS)):
        for parts in group:
            proof.watch(owner.joinpath(*parts))


def archive_settled(owner, proof):
    """四个 complete 还不等于收尾：恢复旧正文、页回收、原像、待删意图都有独立续点。"""
    checkpoint, identity = _load_checkpoint(owner)
    if identity is None or checkpoint.get("unlink"):
        return False
    facts = checkpoint.get("facts") or {}
    manifest = _file_identity(manifest_path(owner))
    if manifest is None or facts.get("manifest") != list(manifest):
        return False
    if not facts.get("store_snapshot") and _store_present(owner):
        return False
    for domain in DOMAIN_ORDER:
        record = (facts.get("domains") or {}).get(domain) or {}
        saved = (checkpoint.get("domains") or {}).get(domain) or {}
        if (not _covered(record) or record.get("error") or saved.get("staged")
                or _durable_baseline(saved.get("caught_up", record.get("caught_up"))) is None):
            return False
        if domain != "runtime":
            continue
        scan = saved.get("missing_scan") or {}
        if (not scan.get("done") or scan.get("rev") != facts.get("revision")
                or scan.get("manifest") != facts.get("manifest")
                or saved.get("legacy_missing_blobs") or record.get("missing_blobs")):
            return False
        floor = record.get("retire_from")
        if floor is not None:
            policy = _retention_policy(owner)
            if policy and not policy.legal_hold and policy.maintenance_enabled and int(policy.audit_days) > 0:
                due = floor + int(policy.audit_days) * _seal_day_seconds()
                memo = checkpoint.get("retire") or {}
                basis = _file_identity(owner.joinpath(*RETENTION_POLICY_PARTS))
                if basis is not None and memo.get("policy") == list(basis):
                    due = max(due, memo.get("next_check", due))
                if due <= time.time():
                    return False
                proof.expires(due)
    return True


# LLM: 暂存块以它所基于的清单发布序号与本域已发布的代次、续点为准：本域每次进度发布都整块消费暂存（封存全部打开段）并把序号
#   加一，序号对不上即已发布；代次或续点对不上说明别的写者（如回退期间的 78aee35b1，它不读检查点、也不动发布序号）推进过本域，
#   暂存的区间可能已被它封存：暂存块作废、其打开段删掉，从清单续点继续，不重封。
# 函数用途: 取检查点里某域仍有效的暂存块；无效或缺失时返回 None。
def _valid_staged(saved: dict, record: dict) -> dict | None:
    staged = saved.get("staged")
    if (not isinstance(staged, dict) or not isinstance(staged.get("progress"), dict)
            or not isinstance(staged.get("open"), list)
            or staged.get("base_seq") != int(record.get("publish_seq") or 0)
            or staged.get("base") != _staged_base(record)):
        return None
    return staged


# 函数用途: 返回暂存块所基于的本域已发布代次与续点。
def _staged_base(record: dict) -> list:
    return [record.get("source_generation"), record.get("source_highwater")]


# 函数用途: 返回作废暂存块里不在段目录中的打开段的删除意图（暂存块有效或缺失时为空）。
def _stale_open(domain: str, saved: dict, staged: dict | None, record: dict) -> list[dict]:
    block = saved.get("staged")
    if staged is not None or not isinstance(block, dict) or not isinstance(block.get("open"), list):
        return []
    listed = {item.get("relative_path") for item in record.get("sealed_segments", [])}
    return [{"domain": domain, "path": item["path"], "seq": None} for item in block["open"]
            if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"] not in listed]


# 函数用途: 把一组删除意图并入已有意图（按路径去重）。
def _with_intents(existing: object, extra: list[dict]) -> list:
    merged = list(existing or [])
    known = {item.get("path") for item in merged if isinstance(item, dict)}
    for intent in extra:
        if intent["path"] not in known:
            merged.append(intent)
            known.add(intent["path"])
    return merged


# 函数用途: 把一个段摘要接进打开段的摘要链。
def _chain(previous: str, digest: str) -> str:
    return hashlib.sha256(f"{previous}:{digest}".encode()).hexdigest()


# 函数用途: 校验 owner 相对路径（不越界、目录链里没有链接）并返回其绝对路径。
def _owner_file(owner_root: Path, relative: str) -> Path:
    root = Path(owner_root).resolve()
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts or len(candidate.parts) < 2:
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_INVALID", "segment path escapes owner root")
    target = root / candidate
    if target.parent.resolve() != target.parent:
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_INVALID", "segment directory is not inside the owner root")
    return target


# LLM: 打开段（开放累积段）：同一源代次、同一期间目录的新段并进一个未发布的段文件，满一片字节预算等发布条件时才封存进清单。
#   组内第一段改名成打开段（段名加“.c”，域入口不会产生这样的名字），之后的段按检查点记下的长度先截断、再写入、fsync，
#   然后删掉小段：崩溃时多出的字节在下次追加或封存时截掉，小段已删而检查点未记时域入口从原续点重新封出同一区间。检查点只记长度、
#   行数、各段长度与摘要链，不随段数膨胀。
# 函数用途: 把本片一个已核验的新段并入对应的打开段，返回更新后的打开段列表。
def _stage_part(owner_root: Path, opened: dict[str, dict], planned_part: tuple[dict, str]) -> None:
    part, relative = planned_part
    item = opened.get(relative)
    if item is not None:
        opened[relative] = _append_part(owner_root, item, part)
        return
    target = _owner_file(owner_root, relative)
    os.replace(_owner_file(owner_root, part["relative_path"]), target)
    _fsync_directory(target.parent)
    opened[relative] = {"generation": part["source_generation"], "dir": relative.rsplit("/", 1)[0], "path": relative,
                        "bytes": part["bytes"], "rows": part["rows"], "lengths": [part["bytes"]],
                        "chain": _chain("", part["sha256"]), "period": part.get("period"),
                        "first_offset": part.get("first_offset"), "end_offset": part.get("end_offset")}


def _stage_targets(opened: list[dict], parts: list[dict], max_segment_bytes: int) -> list[str]:
    """同一计划用于配额、崩溃清理意图和暂存，超限时旋转到新段。"""
    latest = {(item["generation"], item["dir"]): (item["path"], item["bytes"]) for item in opened}
    targets = []
    for part in parts:
        relative = part["relative_path"]
        key = (part["source_generation"], relative.rsplit("/", 1)[0])
        target, used = latest.get(key, ("", 0))
        if not target or (max_segment_bytes and used + part["bytes"] > max_segment_bytes):
            # 原始段可能只含一行且单行超上限，独立留段，避免因截断丢档。
            target, used = f"{relative.removesuffix('.jsonl')}.c.jsonl", 0
        latest[key] = (target, used + part["bytes"])
        targets.append(target)
    return targets


# LLM: 域入口写出小段、编排器还没把它并入打开段时进程被杀，重做的片分段可能不同，那个小段就再没人认领。它与刚封存的段同目录、
#   同名前缀（域前缀 + 源代次标签）、名字包含起止位置和可选内容摘要，又不在段目录里：封存后按名删除，不跟随链接。
#   打开段（.c.jsonl）、段目录里的段（包括 78aee35b1 的小段）和其他前缀的文件一律不动。
# 函数用途: 删除与刚封存的段同目录同前缀、不在段目录里的残留小段。
def _drop_stale_parts(owner_root: Path, records: list[dict], catalog: list[dict]) -> None:
    listed = {item.get("relative_path") for item in catalog}
    for record in records:
        directory, name = record["relative_path"].rsplit("/", 1)
        part_suffix = r"-\d+-\d+(?:-[0-9a-f]{8}|-[0-9a-f]{64})?"
        stem = re.sub(part_suffix + r"\.c\.jsonl$", "", name)
        if stem == name:
            continue
        pattern = re.compile(re.escape(stem) + part_suffix + r"\.jsonl")
        try:
            names = os.listdir(_owner_file(owner_root, f"{directory}/{name}").parent)
        except (OSError, StorageMigrationError):
            continue
        for candidate in names:
            if pattern.fullmatch(candidate) and f"{directory}/{candidate}" not in listed:
                try:
                    unlink_file_beneath(owner_root, (*directory.split("/"), candidate))
                except OSError:
                    continue


# 函数用途: 把一个新段的字节接到打开段已记长度之后并删掉该小段，返回更新后的打开段记录。
def _append_part(owner_root: Path, entry: dict, part: dict) -> dict:
    target = _owner_file(owner_root, entry["path"])
    start = offset = int(entry["bytes"])
    digest = hashlib.sha256()
    source = open_readonly_file_beneath(owner_root, tuple(part["relative_path"].split("/")))
    with os.fdopen(source, "rb") as handle:
        descriptor = os.open(target, os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
        try:
            os.ftruncate(descriptor, start)
            os.lseek(descriptor, start, os.SEEK_SET)
            while chunk := handle.read(_SEGMENT_READ_CHUNK_BYTES):
                digest.update(chunk)
                view = memoryview(chunk)
                while view:
                    written = os.write(descriptor, view)
                    if written <= 0:
                        raise OSError("short write without progress")
                    offset += written
                    view = view[written:]
            if digest.hexdigest() != part["sha256"]:
                raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_MISMATCH",
                                            f"segment {part['relative_path']} changed before staging")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    unlink_file_beneath(owner_root, tuple(part["relative_path"].split("/")))
    _fsync_directory(target.parent)
    firsts = [value for value in (entry.get("first_offset"), part.get("first_offset")) if type(value) is int]
    ends = [value for value in (entry.get("end_offset"), part.get("end_offset")) if type(value) is int]
    return {**entry, "bytes": offset, "rows": int(entry["rows"]) + int(part["rows"]),
            "lengths": [*entry["lengths"], offset - start], "chain": _chain(entry["chain"], part["sha256"]),
            "first_offset": min(firsts) if firsts else None, "end_offset": max(ends) if ends else None}


# LLM: 封存前按检查点逐段复核摘要链（截掉崩溃留下的多余字节），再按全文摘要、字节数与行数独立核验；任一不符即拒绝发布。
# 函数用途: 封存一个打开段并返回其清单记录。
def _seal_open(owner_root: Path, entry: dict, now: float) -> dict:
    target = _owner_file(owner_root, entry["path"])
    whole = hashlib.sha256()
    chain = ""
    try:
        descriptor = os.open(target, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    except FileNotFoundError as exc:
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_INVALID", f"open segment {entry['path']} is missing") from exc
    try:
        if os.fstat(descriptor).st_size < int(entry["bytes"]):
            raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_MISMATCH", f"open segment {entry['path']} is short")
        os.ftruncate(descriptor, int(entry["bytes"]))
        os.lseek(descriptor, 0, os.SEEK_SET)
        for length in entry["lengths"]:
            part = hashlib.sha256()
            remaining = int(length)
            while remaining > 0:
                chunk = os.read(descriptor, min(remaining, _SEGMENT_READ_CHUNK_BYTES))
                if not chunk:
                    raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_MISMATCH", f"open segment {entry['path']} is short")
                part.update(chunk)
                whole.update(chunk)
                remaining -= len(chunk)
            chain = _chain(chain, part.hexdigest())
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    if chain != entry.get("chain"):
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_MISMATCH", f"open segment {entry['path']} changed")
    record = verify_segment(owner_root, {"relative_path": entry["path"], "sha256": whole.hexdigest(),
                                         "bytes": int(entry["bytes"]), "rows": int(entry["rows"])})
    record.update(period=entry.get("period"), source_generation=entry.get("generation"), sealed_at=now)
    if type(entry.get("first_offset")) is int and type(entry.get("end_offset")) is int:
        record.update(first_offset=entry["first_offset"], end_offset=entry["end_offset"])
    return record


# LLM: 待删意图只在条件成立时执行：路径已不在该域段目录里，且（暂存段）该域发布序号已到意图记下的序号。条件不成立说明对应的
#   清单发布没有发生，意图作废（暂存块仍在，下次发布重新生成意图）；路径仍在目录里的文件一律不删。删除失败的意图留在检查点里，
#   本进程对同一份检查点不再重试（检查点下次改写时再试），免得删不掉的文件让每片都读清单。
# 函数用途: 收尾崩溃前未完成的待删意图，返回更新后的 (检查点, 文件身份)。
def _settle_unlinks(owner_root: Path, checkpoint: dict, identity: tuple | None) -> tuple[dict, tuple | None]:
    key = str(owner_root)
    with _STATE_LOCK:
        if identity is not None and (_OWNER_FACTS.get(key) or {}).get("unsettled") == identity:
            return checkpoint, identity
    manifest = _load_manifest(owner_root)
    doomed = []
    for intent in checkpoint.get("unlink") or []:
        if not isinstance(intent, dict) or not isinstance(intent.get("path"), str):
            continue
        record = manifest["domains"].get(intent.get("domain")) or {}
        if any(item.get("relative_path") == intent["path"] for item in record.get("sealed_segments", [])):
            continue
        if intent.get("seq") is not None and int(record.get("publish_seq") or 0) < int(intent["seq"]):
            continue
        doomed.append(intent)
    failed = _unlink_paths(owner_root, [intent["path"] for intent in doomed])
    remaining = [intent for intent in doomed if intent["path"] in failed]
    if remaining != checkpoint.get("unlink"):
        checkpoint = {**checkpoint, "unlink": remaining}
        identity = _write_checkpoint(owner_root, checkpoint)
    if remaining:
        limit = _owner_facts_limit()
        with _STATE_LOCK:
            _owner_entry(key, limit)["unsettled"] = identity
    return checkpoint, identity


# LLM: 不跟随链接地删除 owner 内的段文件，再 fsync 所在目录；目录已空（退役清空的月目录）时一并删除并 fsync 上级目录。
# 函数用途: 删除一组 owner 相对路径的段文件，返回删除失败的路径。
def _unlink_paths(owner_root: Path, paths: list[str]) -> set[str]:
    failed: set[str] = set()
    directories: list[tuple[str, ...]] = []
    for relative in paths:
        parts = tuple(relative.split("/"))
        try:
            unlink_file_beneath(owner_root, parts)
        except OSError:
            failed.add(relative)
            continue
        if parts[:-1] not in directories:
            directories.append(parts[:-1])
    root = Path(owner_root).resolve()
    for directory in directories:
        target = Path(owner_root).joinpath(*directory)
        try:
            if target.is_symlink() or not target.resolve().is_relative_to(root):
                continue
            target.rmdir()
        except OSError:
            _fsync_directory(target)
        else:
            _fsync_directory(target.parent)
    return failed


# 函数用途: fsync 一个目录（打不开时跳过）。
def _fsync_directory(path: Path) -> None:
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


# 函数用途: 返回日期目录名（YYYY-MM 或 YYYY-MM-DD）所指期间结束的 UTC 时刻；名字不是合法日期时返回 None。
def _period_end(part: str) -> float | None:
    import calendar

    try:
        if len(part) == 7:
            year, month = int(part[:4]), int(part[5:])
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
            return float(calendar.timegm((year, month, 1, 0, 0, 0)))
        return float(calendar.timegm(time.strptime(part, "%Y-%m-%d"))) + _seal_day_seconds()
    except (ValueError, OverflowError):
        return None


# 函数用途: 返回一天的秒数（沿用留存扫描模块的同名常量）。
def _seal_day_seconds() -> int:
    from ..memory_store.retention_scan import _DAY_SECONDS

    return _DAY_SECONDS


# LLM: 新记录带 sealed_at；旧记录（78aee35b1）没有，就取路径里最新日期段的期间结束时刻作下界（真正判定时再与文件修改时间取大），
#   宁晚勿早。
# 函数用途: 返回段记录封存时刻的下界；无从判断时返回 None（永不退役）。
def _seal_floor(record: object) -> float | None:
    if not isinstance(record, dict):
        return None
    sealed = record.get("sealed_at")
    if isinstance(sealed, (int, float)) and not isinstance(sealed, bool):
        return float(sealed)
    ends = [_period_end(part) for part in str(record.get("relative_path") or "").split("/")[:-1]
            if _DATE_PART.fullmatch(part)]
    ends = [end for end in ends if end is not None]
    return max(ends) if ends else None


# LLM: 旧记录的期间结束只是下界（旧事件的段可能昨天才封存，期间结束却在一年多以前），封存时刻必须再取文件修改时间的较晚者。
#   修改时间读不出（EIO 等）就是未知，绝不退回下界；段文件不在（ENOENT，新旧记录都查）是段目录与磁盘不一致的完整性事实，
#   同样只报告、不退役。
# 函数用途: 返回段记录的封存时刻：有 sealed_at 用它；旧记录取日期段下界与文件修改时间中较晚的一个；无从判断时返回 None（永不退役）；
#   段文件观测失败时抛出带可恢复错误码的 StorageMigrationError。
def _seal_time(owner_root: Path, record: dict) -> float | None:
    floor = _seal_floor(record)
    if floor is None:
        return None
    try:
        modified = os.lstat(Path(owner_root) / record["relative_path"]).st_mtime
    except FileNotFoundError as exc:
        raise StorageMigrationError("STORAGE_MIGRATION_SEGMENT_MISSING",
                                    f"sealed segment {record['relative_path']} is missing") from exc
    except OSError as exc:
        raise StorageMigrationError("STORAGE_MIGRATION_SEAL_TIME_UNAVAILABLE",
                                    f"{type(exc).__name__}: seal time of {record['relative_path']} is unavailable") from exc
    return floor if "sealed_at" in record else max(floor, modified)


# LLM: 与运行库保留通道同一个严格加载器（memory_store.retention_scan._load_policy，只读引用）；读不出、不安全时不退役。
# 函数用途: 读取 owner 留存策略（按文件身份缓存），返回策略或 None。
def _retention_policy(owner_root: Path):
    from ..memory_store.retention_scan import _load_policy

    key = str(owner_root)
    path = Path(owner_root).joinpath(*RETENTION_POLICY_PARTS)
    identity = _file_identity(path)
    with _STATE_LOCK:
        entry = _OWNER_FACTS.get(key)
        if entry is not None and "policy" in entry and entry.get("policy_identity") == identity:
            return entry["policy"]
    policy = None
    if identity is not None:
        try:
            policy, failure = _load_policy(path)
        except Exception:
            policy, failure = None, True
        policy = policy if failure is None else None
    limit = _owner_facts_limit()
    with _STATE_LOCK:
        _owner_entry(key, limit).update(policy=policy, policy_identity=identity)
    return policy


# LLM: 空闲片的廉价判定：小事实里的最早可退役时刻（封存时刻下界的最小值）加 audit_days 未到就不读清单；到了才整份读一次清单，
#   在一片字节预算内挑出到期段退役。策略缺失/不安全、整 owner legal hold、audit_days<=0（永久保留）一律不退役。
#   进程内备忘（以策略文件身份为准，策略一改即重判）：被 hold 的段与磁盘上已不在的段记下后不再重读、重查；完整扫过一遍仍无可退役段时，
#   记下下次检查时刻 = min(下一段到期, now + audit_days)，之前的空闲片不再读清单，否则一个被 hold 的到期段（或期间结束早于
#   保留期的旧记录）会让每次空闲片都整份读清单。之后新封存的段封存时刻不早于本次扫描、最早 now + audit_days 才到期，所以这一
#   时刻不受之后清单变化影响；它连同策略身份记进检查点，新进程的空闲片同样不必为退役判定读清单。
# 函数用途: 运行域已追平的空闲片里按需推进一片冷段退役，返回 (退役的段数, 可恢复的观测错误码或 None)。
def _retire_runtime_if_due(owner_root: Path, key: str, checkpoint: dict, small: dict, now: float,
                           max_bytes: int) -> tuple[int, str | None]:
    retire_from = small.get("retire_from")
    if not isinstance(retire_from, (int, float)):
        return 0, None
    policy = _retention_policy(owner_root)
    # 退役是删除动作，与运行库保留通道同口径：owner 关闭维护（maintenance_enabled=false）时迁移照常封存，但不退役任何段。
    if (policy is None or policy.legal_hold or not policy.maintenance_enabled
            or int(policy.audit_days) <= 0):
        return 0, None
    cutoff = now - int(policy.audit_days) * _seal_day_seconds()
    if retire_from > cutoff:
        return 0, None
    with _STATE_LOCK:
        entry = _OWNER_FACTS.get(key) or {}
        basis = entry.get("policy_identity")
        memo = entry.get("retire_memo")
    if not isinstance(memo, dict) or memo.get("basis") != basis:
        stored = checkpoint.get("retire")
        persisted = (stored.get("next_check") if isinstance(stored, dict) and basis is not None
                     and stored.get("policy") == list(basis) else None)
        memo = {"basis": basis, "held": set(),
                "next_check": persisted if isinstance(persisted, (int, float)) and not isinstance(persisted, bool) else None}
    if memo["next_check"] is not None and now < memo["next_check"]:
        return 0, None
    retired, next_check, complete, failure = _retire_runtime_slice(owner_root, key, checkpoint, policy, cutoff, now,
                                                                   max_bytes, memo["held"])
    if retired or not complete:
        memo["next_check"] = None
    else:
        horizon = now + int(policy.audit_days) * _seal_day_seconds()
        memo["next_check"] = horizon if next_check is None else min(next_check, horizon)
        if basis is not None:
            _write_checkpoint(owner_root, {**checkpoint, "retire": {"policy": list(basis),
                                                                    "next_check": memo["next_check"]}})
    limit = _owner_facts_limit()
    with _STATE_LOCK:
        _owner_entry(key, limit)["retire_memo"] = memo
    return retired, failure


# 函数用途: 合并经策略正式退役的运行段偏移区间，保证集合紧凑有序。
def _merge_retired_ranges(existing: object, removed: list[dict]) -> list[list[int]]:
    intervals: list[tuple[int, int]] = []
    if isinstance(existing, list):
        for pair in existing:
            if (isinstance(pair, (list, tuple)) and len(pair) == 2
                    and type(pair[0]) is int and type(pair[1]) is int and pair[0] <= pair[1]):
                intervals.append((pair[0], pair[1]))
    for item in removed:
        first, end = item.get("first_offset"), item.get("end_offset")
        if type(first) is int and type(end) is int and first <= end:
            intervals.append((first, end))
    if not intervals:
        return []
    intervals.sort()
    merged: list[list[int]] = [[intervals[0][0], intervals[0][1]]]
    for lo, hi in intervals[1:]:
        if lo <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    return merged


# LLM: user Decision 1：只退役运行域 data/runtime/archive/<YYYY-MM>/ 下、封存时刻 + audit_days 已过的段。有按任务的 legal hold
#   时逐段读出各行的 agent_run_id，属于被 hold 的任务（或身份链不可判定）的段保留；读段字节以一片字节预算为界（至少一段）。
#   顺序：检查点先记待删意图 -> 清单发布（段记录移入紧凑退役摘要：段数、行数、字节、覆盖到的最大偏移与摘要链）-> 删文件、
#   fsync 目录、删空月目录 -> 清掉意图；任一步之后崩溃都幂等（路径仍在段目录里就不删）。续点、代次、待补表不动，保留期覆盖不变。
#   封存时刻观测失败（EIO 等，可恢复）的段本轮保留、报告错误码，本轮不算完整扫过（下次到访照常重试）；其余段照常独立判定。
#   段文件不在（ENOENT）是不会自愈的完整性事实：记录保留、本轮报告一次错误码，路径记进备忘的跳过集合，本轮仍算完整扫过，
#   下次检查时刻照常落定；否则这一条记录会让之后每个空闲片都整份重读清单、重查全部段（策略一改备忘即重判）。
# 函数用途: 推进一片运行域冷段退役，返回 (退役的段数, 下一段到期的时刻, 是否完整扫过段目录, 可恢复的观测错误码或 None)。
def _retire_runtime_slice(owner_root: Path, key: str, checkpoint: dict, policy, cutoff: float, now: float,
                          max_bytes: int, held_paths: set) -> tuple[int, float | None, bool, str | None]:
    manifest = _load_manifest(owner_root)
    held = tuple(policy.legal_hold_task_ids)
    days = int(policy.audit_days) * _seal_day_seconds()
    chosen: list[dict] = []
    scanned = 0
    next_check: float | None = None
    complete = True
    failure: str | None = None
    for item in (manifest["domains"].get("runtime") or {}).get("sealed_segments", []):
        parts = tuple(str(item.get("relative_path") or "").split("/"))
        layout = parts[len(RETIRE_ARCHIVE_PARTS):-2]
        if (parts[:len(RETIRE_ARCHIVE_PARTS)] != RETIRE_ARCHIVE_PARTS or layout not in ((), ("day",), ("week",))
                or len(parts) < len(RETIRE_ARCHIVE_PARTS) + 2
                or not _DATE_PART.fullmatch(parts[-2]) or item["relative_path"] in held_paths):
            continue
        try:
            sealed = _seal_time(owner_root, item)
        except StorageMigrationError as exc:
            failure = failure or exc.code
            if exc.code == "STORAGE_MIGRATION_SEGMENT_MISSING":
                held_paths.add(item["relative_path"])
            else:
                complete = False
            continue
        if sealed is None:
            continue
        if sealed > cutoff:
            next_check = sealed + days if next_check is None else min(next_check, sealed + days)
            continue
        if scanned >= max_bytes:
            complete = False
            break
        scanned += int(item.get("bytes") or 0)
        if held and _segment_touches_held(owner_root, item, held):
            held_paths.add(item["relative_path"])
            continue
        chosen.append(item)
    if not chosen:
        return 0, next_check, complete, failure
    paths = [item["relative_path"] for item in chosen]
    intents = [{"domain": "runtime", "path": path, "seq": None} for path in paths]
    _write_checkpoint(owner_root, {**checkpoint, "unlink": list(checkpoint.get("unlink") or []) + intents})

    # 函数用途: 把到期段的记录移出段目录、并入退役摘要。
    def retire(data: dict) -> None:
        entry = dict(data["domains"].get("runtime") or {})
        gone = set(paths)
        removed = [item for item in entry.get("sealed_segments", []) if item.get("relative_path") in gone]
        summary = dict(entry.get("retired") or {})
        digest = str(summary.get("digest") or "")
        for item in removed:
            digest = _chain(digest, f"{item.get('relative_path')}:{item.get('sha256')}")
        offsets = [int(item["end_offset"]) for item in removed if type(item.get("end_offset")) is int]
        ranges = _merge_retired_ranges(summary.get("ranges"), removed)
        summary.update(segments=int(summary.get("segments") or 0) + len(removed),
                       rows=int(summary.get("rows") or 0) + sum(int(item.get("rows") or 0) for item in removed),
                       bytes=int(summary.get("bytes") or 0) + sum(int(item.get("bytes") or 0) for item in removed),
                       highwater=max([int(summary.get("highwater") or 0), *offsets]), digest=digest, at=now,
                       audit_days=int(policy.audit_days))
        if ranges:
            summary["ranges"] = ranges
        entry.update(sealed_segments=[item for item in entry.get("sealed_segments", [])
                                      if item.get("relative_path") not in gone], retired=summary)
        data["domains"]["runtime"] = entry

    _, published_facts = _publish_manifest(owner_root, retire)
    failed = _unlink_paths(owner_root, paths)
    _checkpoint_after_publish(owner_root, key, checkpoint, published_facts, "runtime", {},
                              list(checkpoint.get("unlink") or []) + [intent for intent in intents if intent["path"] in failed])
    return len(chosen), None, False, failure


# 函数用途: 判断一个运行段里是否有属于被 hold 任务（或身份链不可判定）的行；读不出时按“有”处理（保留）。
def _segment_touches_held(owner_root: Path, item: dict, held: tuple[str, ...]) -> bool:
    from ..runtime_db.history_retention import _held_agent_runs
    from ..runtime_db.repository import RuntimeRepository
    from ..runtime_db.schema import runtime_db_path

    runs: set[str] = set()
    try:
        descriptor = open_readonly_file_beneath(owner_root, tuple(item["relative_path"].split("/")))
        with os.fdopen(descriptor, "rb") as handle:
            for line in handle:
                payload = json.loads(line).get("payload")
                runs.add(str(payload.get("agent_run_id") or "") if isinstance(payload, dict) else "")
        if "" in runs:
            return True
        repository = RuntimeRepository(runtime_db_path(Path(owner_root)), read_only=True)
        with repository._runtime_connection() as conn:
            return bool(_held_agent_runs(conn, runs, held))
    except Exception:
        return True
