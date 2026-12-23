# LLM: blocking=False沿原try-file-lock，抢不到显式失败；直接JSON替换在原锁内先读当前header拒写高代际，JSON字节/CAS/锁身份不变，不签执行许可。
# 模块用途: 可选deadline只守原IO末步骤，不签权；None默认与所有原锁/序列化保持。
# 模块用途: 供原任务refs与发布使用同一原文件事务，并可拒绝显式等待。
# LLM: Gateway原文件队列读写和只读统计；首次prepare沿原T内单次提交，延迟callback不得越过PID/thread/退出边界，不由计数派生许可或终态。
# 模块用途: 保持请求文件格式、原子写入和轻量目录统计，不执行业务逻辑。
from __future__ import annotations

"""provides deterministic JSON-file queue IO helpers for gateway protocol files.

这个文件只管 gateway 文件队列的基础读写。
比如写请求文件、读响应文件、数队列里有多少 JSON、追加历史流水。
这里不执行业务，只保证文件格式和移动规则稳定。
"""

import errno
import hashlib
import json
import logging
import os
import sqlite3
import stat
import sys
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from io import TextIOBase
from pathlib import Path
from typing import Literal

from ..common import nofollow_fs
from ..common.fast_dataclass import fast_frozen
from ..common.json_io import (
    _descriptor_matches_lock_path,
    _read_raw_file_bytes,
    check_io_deadline,
    lock_descriptor_still_current,
    path_thread_lock,
    serialize_private_json_no_newline,
    write_private_json_file_atomic_no_newline_unlocked,
)
from ..common.json_io import (
    locked_json_path as locked_private_json_path,
)
from ..common.keyed_heap import KeyedHeap
from ..common.logical_reference_ids import GATEWAY_REQUEST_ID_PREFIX
from ..common.nofollow_fs import (
    directory_real_path,
    open_directory_beneath,
    open_private_lock_at_path_tightened,
    open_verified_nofollow_directory,
    read_bytes_beneath,
)
from ..concurrency.retry import bind_retry_remaining
from ..contracts.optimization_contracts import require_schema_generation
from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_ENTRIES, STORAGE_LANE_SLICE_MS
from ..runtime_errors import DataCorruptionError, runtime_error_report
from .gateway_state_bounds import GATEWAY_RECORD_MAX_BYTES
from .paths import GatewayPaths, gateway_paths_from_root
from .standalone_stop import NORMAL_STOP_KINDS, STANDALONE_STOP_SCHEMA

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows import guard.
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX import guard.
    msvcrt = None

_path_lock = path_thread_lock
_KEPT_FILES_MOD = None


def _kept_files():
    global _KEPT_FILES_MOD
    if _KEPT_FILES_MOD is None:
        from ..user_space import kept_files as mod
        _KEPT_FILES_MOD = mod
    return _KEPT_FILES_MOD


@dataclass
class _ActiveTurnBuffer:
    raw_text: str
    dirty: bool = False
    depth: int = 0


_ACTIVE_TURN_LOCK = threading.Lock()
_ACTIVE_TURN_BUFFERS: dict[Path, _ActiveTurnBuffer] = {}


def gateway_record_exists(path: Path) -> bool:
    with _ACTIVE_TURN_LOCK:
        if path in _ACTIVE_TURN_BUFFERS:
            return True
    kept = _kept_files()
    if kept.active_ref(path) is not None:
        return kept.exists(path)
    return path.is_file()


def list_gateway_json_files(directory: Path) -> list[Path]:
    kept = _kept_files()
    if kept.active_dir(directory) is not None:
        return kept.listing(directory, "*.json")
    if not directory.exists():
        return []
    return sorted(directory.glob("*.json"))


def read_buffered_active_payload(path: Path) -> dict | None:
    with _ACTIVE_TURN_LOCK:
        entry = _ACTIVE_TURN_BUFFERS.get(path)
        raw = None if entry is None else entry.raw_text
    if raw is None:
        return None
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else None


def _read_buffered_active_text(path: Path) -> str | None:
    with _ACTIVE_TURN_LOCK:
        entry = _ACTIVE_TURN_BUFFERS.get(path)
        return None if entry is None else entry.raw_text


def _stage_active_turn_text(path: Path, raw_text: str) -> bool:
    with _ACTIVE_TURN_LOCK:
        entry = _ACTIVE_TURN_BUFFERS.get(path)
        if entry is None:
            return False
        entry.raw_text = raw_text
        entry.dirty = True
        return True


def flush_active_turn_buffer(path: Path, *, durable: bool = True) -> bool:
    with _ACTIVE_TURN_LOCK:
        entry = _ACTIVE_TURN_BUFFERS.get(path)
        if entry is None or not entry.dirty:
            return False
        raw_bytes = entry.raw_text.encode("utf-8")
    _kept_files().write(path, raw_bytes, durable=durable)
    with _ACTIVE_TURN_LOCK:
        current = _ACTIVE_TURN_BUFFERS.get(path)
        if current is entry and current.raw_text.encode("utf-8") == raw_bytes:
            current.dirty = False
    return True


def discard_active_turn_buffer(path: Path) -> None:
    with _ACTIVE_TURN_LOCK:
        _ACTIVE_TURN_BUFFERS.pop(path, None)


@contextmanager
def active_turn_buffer_scope(path: Path):
    kept = _kept_files()
    if kept.active_ref(path) is None:
        yield
        return
    with _ACTIVE_TURN_LOCK:
        existing = _ACTIVE_TURN_BUFFERS.get(path)
        if existing is not None:
            existing.depth += 1
        else:
            existing = None
    if existing is None:
        try:
            raw_text = kept.read(path).decode("utf-8")
        except FileNotFoundError:  # absent: processing record removed before scope entered
            yield
            return
        with _ACTIVE_TURN_LOCK:
            entry = _ACTIVE_TURN_BUFFERS.get(path)
            if entry is None:
                entry = _ActiveTurnBuffer(raw_text=raw_text, dirty=False, depth=1)
                _ACTIVE_TURN_BUFFERS[path] = entry
            else:
                entry.depth += 1
    try:
        yield
    finally:
        flush_bytes: bytes | None = None
        with _ACTIVE_TURN_LOCK:
            entry = _ACTIVE_TURN_BUFFERS.get(path)
            if entry is not None:
                entry.depth -= 1
                if entry.depth <= 0:
                    _ACTIVE_TURN_BUFFERS.pop(path, None)
                    if entry.dirty:
                        flush_bytes = entry.raw_text.encode("utf-8")
        if flush_bytes is not None and kept.exists(path):
            kept.write(path, flush_bytes, durable=True)


_O_DIRECTORY = int(os.__dict__.get("O_DIRECTORY", 0))
_O_NOFOLLOW = int(os.__dict__.get("O_NOFOLLOW", 0))
_O_NONBLOCK = int(os.__dict__.get("O_NONBLOCK", 0))
_O_CLOEXEC = int(os.__dict__.get("O_CLOEXEC", 0))
_O_BINARY = int(os.__dict__.get("O_BINARY", 0))


class _LockDescriptorHandle:
    """轻量原始锁文件描述符包装，省去每次取锁的 os.fdopen(io.open) 缓冲分配。"""

    __slots__ = ("_fd", "opened_real_path")

    def __init__(self, descriptor: int, opened_real_path: bytes | None = None) -> None:
        self._fd = int(descriptor)
        self.opened_real_path = opened_real_path

    def fileno(self) -> int:
        if self._fd < 0:
            raise ValueError("I/O operation on closed lock descriptor")
        return self._fd

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        return os.lseek(self.fileno(), offset, whence)

    def tell(self) -> int:
        return os.lseek(self.fileno(), 0, os.SEEK_CUR)

    def write(self, data: bytes) -> int:
        return os.write(self.fileno(), data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        descriptor = self._fd
        if descriptor >= 0:
            self._fd = -1
            os.close(descriptor)

    def __enter__(self) -> _LockDescriptorHandle:
        return self

    def __exit__(self, exc_type=None, exc=None, tb=None) -> None:
        self.close()


GATEWAY_REQUEST_FINGERPRINT_SCHEMA = "gateway_request_fingerprint.v1"
_GATEWAY_REQUEST_FINGERPRINT_KEYS = (
    "kind",
    "goal",
    "prompt",
    "source",
    "user_id",
    "channel",
    "conversation",
    "metadata",
    "system_task",
    "inject",
    "prompt_files",
    "input_media",
    "save",
    "include_prompt",
    "resume_context",
    "client_capabilities",
)


# LLM: Gateway JSON 读口用独立字段区分正文、读取错误与暂时锁忙；调用方不得把竞争误判为缺失或损坏。
# 类用途: 返回一次 JSON 读取的正文和错误分类，供状态读取与队列调用方决定是否重试。
@fast_frozen
@dataclass(frozen=True, slots=True)
class GatewayJsonReadReport:
    payload: dict
    load_error: dict | None = None
    # LLM: 取锁失败（身份核对重试耗尽、取锁被打断）是暂时竞争，不是数据损坏：单独置位，供调用方
    #   按“可重试的锁失败”处理；不读它、只看 load_error 的调用方行为保持原样。
    lock_busy: bool = False
    durability_pending: bool = False
    # LLM: B5A：读取因暂时性故障失败（见 _transient_read_failure）时置位，稍后重读可能成功；load_error 照常给出。
    transient: bool = False
    source_error: Exception | None = field(default=None, compare=False, repr=False)


# LLM: Gateway 指纹包含 owner、会话、提示、任务及不可变媒体引用等执行选项，不含可变租约/状态/投影；以调用方文件名 ID 覆盖正文别名，修改须联查幂等入队。
# 函数用途: 计算 Gateway 请求不可变身份与执行内容的稳定指纹。
def gateway_request_fingerprint(payload: dict, request_id: str) -> str:
    canonical_id = str(request_id or "").strip()
    immutable: dict[str, object] = {"id": canonical_id}
    if "request_id" in payload:
        immutable["request_id"] = canonical_id
    for key in _GATEWAY_REQUEST_FINGERPRINT_KEYS:
        if key in payload:
            immutable[key] = payload.get(key)
    encoded = json.dumps(
        immutable,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# LLM: Gateway 已存指纹及 schema 必须匹配规范重算；旧记录缺值可由调用方显式补齐，不允许把冲突记录当旧格式重写。
# 函数用途: 校验已保存的 Gateway 请求指纹，并返回当前正确值。
def validated_gateway_request_fingerprint(payload: dict, request_id: str) -> str:
    expected = gateway_request_fingerprint(payload, request_id)
    stored = str(payload.get("request_fingerprint") or "").strip()
    schema = str(payload.get("request_fingerprint_schema") or "").strip()
    if stored and (
        schema != GATEWAY_REQUEST_FINGERPRINT_SCHEMA
        or stored != expected
    ):
        raise DataCorruptionError(
            "gateway request fingerprint conflicts with immutable request content"
        )
    if schema and schema != GATEWAY_REQUEST_FINGERPRINT_SCHEMA:
        raise DataCorruptionError("gateway request fingerprint schema is invalid")
    return expected


# LLM: 兼容旧名称但不保留无栅栏写者；与原私有原子入口同编码，遇高代际在原文件锁内拒写。
# 函数用途: 将旧直接写名称收敛到同一R1安全写入口。
_GATEWAY_DURABILITY_WRITE = ContextVar[tuple[Path, str] | None]("gateway_durability_write", default=None)


@contextmanager
def gateway_durability_write_scope(path: Path, phase: str):
    """保留原 writer 调用形状，耐久阶段只作用于当前同步调用的准确文件。"""
    token = _GATEWAY_DURABILITY_WRITE.set((path, phase))
    try:
        yield
    finally:
        _GATEWAY_DURABILITY_WRITE.reset(token)


class GatewayInitialWriteConflict(FileExistsError):
    """另一提交者已经发表了首次回执。"""


gateway_initial_write_path: ContextVar[Path | None] = ContextVar("gateway_initial_write_path", default=None)


def write_json_file(path: Path, payload: dict) -> None:
    write_json_file_atomic(path, payload)


# LLM: 队列文件（请求/响应/状态）都是宿主自己的运行数据，一律按私有权限落盘：目录 0700、文件出生 0600、
#   已有宽权限文件下次写入即收紧。读写方（TUI、适配器、派活工具、后台服务）都是同一个系统用户，
#   收紧到 0600 不影响它们；内容格式与原来逐字节一致（indent=2、sort_keys、无尾换行）。
#   C显式False只尝试原common写锁及同一unlocked原语；不能因资源忙跳过锁或假写成功，默认True沿原body。
# 函数用途: 原子替换本人JSON；可选deadline与try锁到同一末writer，原默认行为保留。
# LLM: R1在原private JSON锁内核原header和输入，不能在检查与replace间让迁移写者插入；deadline不授予权限。
#   canonical终态/输入回执先登记可重放变更，再沿同一writer发布；索引不决定业务状态或确认结算。
#   S5-1：直接新建 processing 记录的写入同样先登记活动索引意图再写（登记失败原写入不进行）。
# 函数用途: 沿原锁和序列化原子写入，拒绝覆盖当前进程不理解的存储代际。
@contextmanager
def _ready_projection_scope(path: Path, payload: dict, *, blocking: bool, deadline: float | None, after_ready,
                            directory_before: tuple[str, str] | None):
    from .request_active_index import processing_active_change
    from .request_ready_index import pending_ready_change

    armed = _armed_request_deadline()
    effective = deadline
    if armed is not None:
        armed_deadline = _effective_request_lock_deadline(armed)
        effective = armed_deadline if deadline is None else min(deadline, armed_deadline)
    try:
        with (pending_ready_change(path, payload, blocking=blocking, deadline=effective, after_ready=after_ready,
                                   directory_before=directory_before),
              processing_active_change(path, payload, blocking=blocking, deadline=effective)):
            yield
    except BlockingIOError as exc:
        if armed is None or not armed.http or isinstance(exc, GatewayLockDeadlineExpired):
            raise
        raise GatewayLockDeadlineExpired() from exc


def _return_inbox_after_receipt(
    path: Path, payload: dict, *, inbox_paths: GatewayPaths | None = None,
) -> None:
    """活动或已消费的入站回执无需继续占用 pending 容量。"""
    if (path.parent.name != "input_receipts" or path.suffix != ".json"
            or payload.get("schema_version") != "gateway_input_receipt.v2"
            or payload.get("state") not in {"active_pending", "consumed"}
            or payload.get("request_id") != path.stem):
        return
    from .inbox_fairness import release_gateway_inbox

    root = path.parent.parent
    policy = inbox_paths.inbox_policy if inbox_paths is not None and inbox_paths.root == root else None
    release_gateway_inbox(gateway_paths_from_root(root, inbox_policy=policy), path.stem)


def write_json_file_atomic(
    path: Path, payload: dict, *, blocking: bool = True, deadline: float | None = None, sort_keys: bool = True,
    durability: str = "", inbox_paths: GatewayPaths | None = None,
    write_stage: Callable[[str], None] | None = None,
    prepared_path: Path | None = None,
) -> None:
    from .request_ready_index import pending_ready_directory_stamp

    if (cleanup_deadline := gateway_cleanup_deadline()) is not None:
        deadline = cleanup_deadline if deadline is None else min(deadline, cleanup_deadline)
    check_io_deadline(deadline)
    require_schema_generation(payload)
    ready = ExitStack()
    directory_before = pending_ready_directory_stamp(path)
    if write_stage is not None:
        write_stage("lock")
    with _private_json_lock(path, blocking=blocking):
        if write_stage is not None:
            write_stage("validate")
        current, _readable, _raw, _version = _read_json_dict_unlocked_report(path)
        require_schema_generation(current)
        kept = _kept_files()
        is_kept = kept.active_ref(path) is not None
        if (prepared_path is not None or gateway_initial_write_path.get() == path) and (
            _version is not None or (kept.exists(path) if is_kept else (os.name == "nt" and os.path.lexists(path)))
        ):
            raise GatewayInitialWriteConflict(path)
        check_io_deadline(deadline)
        if not is_kept:
            from .recovery_pending_index import record_canonical_change

            armed = _armed_request_deadline() if blocking else None
            if armed is not None and (armed.http or armed.cleanup):
                armed_deadline = _effective_request_lock_deadline(armed)
                projection_deadline = armed_deadline if deadline is None else min(armed_deadline, deadline)
                try:
                    record_canonical_change(path, blocking=blocking, deadline=projection_deadline)
                except BlockingIOError as error:
                    # 原 SQLite 写事务尚未提交并已退出，canonical 写入尚未进入。
                    raise GatewayLockDeadlineExpired() from error
            else:
                record_canonical_change(path, blocking=blocking, deadline=deadline)
        with _ready_projection_scope(path, payload, blocking=blocking, deadline=deadline, after_ready=ready.callback,
                                     directory_before=directory_before):
            # 先完成两种索引的可恢复登记，再标记进入 canonical 写入。
            _mark_gateway_request_started()
            check_io_deadline(deadline)
            options = {} if deadline is None else {"deadline": deadline}
            scoped = _GATEWAY_DURABILITY_WRITE.get()
            if not durability and scoped is not None and path == scoped[0]:
                durability = scoped[1]
            if durability:
                from .durable_commit import durable_writer_options

                options.update(durable_writer_options(durability))
            if write_stage is not None:
                write_stage("write")
            try:
                if prepared_path is None:
                    staged = False
                    if is_kept and not durability:
                        serialized = serialize_private_json_no_newline(payload, sort_keys=sort_keys)
                        staged = _stage_active_turn_text(path, serialized)
                    if not staged:
                        write_private_json_file_atomic_no_newline_unlocked(path, payload, sort_keys=sort_keys, **options)
                elif is_kept:
                    kept.write(path, prepared_path.read_bytes())
                    _unlink_tmp_file(prepared_path)
                else:
                    # 首次发布的私有文件已经刷盘，仍通过原事务核对目标、代次和截止时间。
                    prepared_path.replace(path)
            finally:
                if write_stage is not None:
                    write_stage("release")
    # 唤醒是提交后的提示，消费者此时才可取得原请求文件锁。
    ready.close()
    _return_inbox_after_receipt(path, payload, inbox_paths=inbox_paths)


def repair_incomplete_terminal_projection(
    root: Path, path: Path, payload: dict | None, *, duplicate: dict | None = None,
) -> None:
    """仅在同一回合已确认终态后使用。父链、原件和提交目标都相对同一受信根核验。"""
    from ..local_storage.cold_segment_engine import file_stamp, unlink_verified_leaf

    parts = path.relative_to(root).parts
    if path.suffix != ".json" or path.name.startswith("."):
        raise ValueError("expected a derived gateway terminal record")
    if parts[:-1] == ("projection_state", "terminal_complete") and payload is not None:
        kind = "confirmation"
    elif parts[:-1] == ("responses",) and payload is not None:
        kind = "responses"
    elif parts[:-1] in {("requests", "done"), ("requests", "failed")}:
        kind = parts[1]
    else:
        raise ValueError("expected a derived gateway terminal record")
    deadline = gateway_cleanup_deadline()
    check_io_deadline(deadline)
    kept = _kept_files()
    if kept.active_ref(path) is not None:
        with _private_json_lock(path):
            check_io_deadline(deadline)
            found = kept.read_with_stat(path)
            if found is None:
                raise BlockingIOError("gateway terminal projection moved before repair")
            try:
                current = json.loads(found[0])
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                if duplicate is not None:
                    raise BlockingIOError("gateway terminal projection changed before repair") from exc
                reason = type(exc).__name__
            else:
                if (payload is not None or duplicate is None
                        or serialize_private_json_no_newline(current) != serialize_private_json_no_newline(duplicate)):
                    raise BlockingIOError("gateway terminal projection changed before repair")
                require_schema_generation(current)
                reason = None
            check_io_deadline(deadline)
            if payload is None:
                kept.remove(path, missing_ok=True)
            else:
                require_schema_generation(payload)
                kept.write(path, serialize_private_json_no_newline(payload).encode("utf-8"))
        if reason:
            logging.getLogger(__name__).warning(
                "GATEWAY_TERMINAL_PROJECTION_REBUILT artifact=%s reason=%s", kind, reason,
            )
        return
    parents = []
    os.close(open_directory_beneath(root, parts[:-1], observations=parents, require_dir_fd=True))
    with _private_json_lock(path):
        check_io_deadline(deadline)
        before = nofollow_fs.read_bytes_snapshot_beneath(
            root, parts, max_bytes=1024 * 1024, require_dir_fd=True,
        )
        if before is None or before.parents != tuple(parents):
            raise BlockingIOError("gateway terminal projection moved before repair")
        if before.stat.st_uid != os.geteuid():
            raise PermissionError("gateway terminal projection owner unconfirmed")
        try:
            current = json.loads(before.content)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            if duplicate is not None:
                raise BlockingIOError("gateway terminal projection changed before repair") from exc
            reason = type(exc).__name__
        else:
            if (payload is not None or duplicate is None
                    or serialize_private_json_no_newline(current) != serialize_private_json_no_newline(duplicate)):
                raise BlockingIOError("gateway terminal projection changed before repair")
            require_schema_generation(current)
            reason = None
        expected = file_stamp(before.stat)
        changed = BlockingIOError("gateway terminal projection changed during repair")

        def recheck():
            check_io_deadline(deadline)
            parent = open_directory_beneath(root, parts[:-1], expected_identities=before.parents, require_dir_fd=True)
            try:
                if file_stamp(os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)) != expected:
                    raise changed
            finally:
                os.close(parent)

        check_io_deadline(deadline)
        if payload is None:
            # 另一展示目录只移走复验过的半截副本或同一终态副本。
            parent = open_directory_beneath(root, parts[:-1], expected_identities=before.parents, require_dir_fd=True)
            try:
                unlink_verified_leaf(parent, parts[-1], expected, changed=changed)
            finally:
                os.close(parent)
        else:
            require_schema_generation(payload)
            content = serialize_private_json_no_newline(payload).encode("utf-8")
            nofollow_fs.write_chunks_atomic_beneath(root, parts, (content,), before_replace=recheck)
    if reason:
        logging.getLogger(__name__).warning(
            "GATEWAY_TERMINAL_PROJECTION_REBUILT artifact=%s reason=%s", kind, reason,
        )


# LLM: Gateway 临时文件清理只吞 OSError，不影响替换首因；调用方负责确定该路径确为自身暂存文件。
# 函数用途: 尽力删除临时文件；删除失败不影响已经完成或即将重试的替换。
def _unlink_tmp_file(tmp: Path) -> None:
    try:
        tmp.unlink()
    except OSError:
        pass


# LLM: Gateway 替换辅助入口仅对 PermissionError 作八次递增短等待；成功会移动暂存文件，耗尽传播原异常，不扩大重试类型。
# 函数用途: 将临时文件替换到目标，遇短暂权限占用时重试，最终失败仍由调用方处理。
def _replace_with_retry(tmp: Path, path: Path) -> None:
    last_error: OSError | None = None
    for attempt in range(8):
        try:
            tmp.replace(path)
            return
        except PermissionError as exc:
            last_error = exc
            time.sleep(0.01 * (attempt + 1))
    if last_error is not None:
        raise last_error


# LLM: Gateway 简化读口仅投影报告 payload，错误细分由 read_json_file_report 提供；需要区分缺失/锁忙的调用方不可依赖空字典。
# 函数用途: 读取热 JSON 或已封存回执正文，不向调用方返回诊断字段。
def read_json_file(path: Path) -> dict:
    return read_json_file_report(path).payload


# LLM: 可选False只透传原gateway读锁，忙仍保原lock_busy分类；默认等待、JSON校验和错误报告不变，不能把busy当缺失/损坏。
# 函数用途: 原JSON读取仍保报告分类；可选预算在拿锁和读取后核，不把过期当空。
# LLM: 热文件缺失时只查询已提交不可变段，不重建热文件；损坏归档不能洗成不存在。
# 函数用途: 沿同一原JSON读口透明回读封存的请求或答复。
def read_json_file_report(path: Path, *, context: str = "gateway.json.read", blocking: bool = True, deadline: float | None = None) -> GatewayJsonReadReport:
    if (cleanup_deadline := gateway_cleanup_deadline()) is not None:
        deadline = cleanup_deadline if deadline is None else min(deadline, cleanup_deadline)
    check_io_deadline(deadline)
    archive_budget = {} if deadline is None else {"deadline": deadline}
    try:
        buffered = _read_buffered_active_text(path)
        if buffered is not None:
            payload = json.loads(buffered)
        elif _kept_files().active_ref(path) is not None:
            kept = _kept_files()
            try:
                raw = kept.read(path)
            except FileNotFoundError:  # absent: live kept record missing; fall through to sealed archive lookup
                archived = lookup_gateway_receipt_bytes(path, no_repair=True, **archive_budget)
                if archived is None:
                    return GatewayJsonReadReport({})
                raw = archived
            payload = json.loads(raw)
        elif not path.exists():
            archived = lookup_gateway_receipt_bytes(path, no_repair=True, **archive_budget)
            if archived is None:
                return GatewayJsonReadReport({})
            payload = json.loads(archived)
        else:
            with _locked_json_path(path, blocking=blocking):
                check_io_deadline(deadline)
                try:
                    raw = _read_raw_file_bytes(path)
                except FileNotFoundError:
                    # 在 exists 与原文件锁之间完成回收的读者，仍能取得同一提交。
                    raw = lookup_gateway_receipt_bytes(path, no_repair=True, **archive_budget)
                    if raw is None:
                        raise
                payload = json.loads(raw)
    except (BlockingIOError, InterruptedError) as exc:
        if isinstance(exc, GatewayLockDeadlineExpired):
            request = _gateway_request_deadline()
            if request is not None and (request.http or request.cleanup):
                raise
        # LLM: BlockingIOError/InterruptedError 都是 OSError 子类，必须在下面的 catch-all 之前单独
        #   识别：锁忙（含身份核对重试耗尽）要保持“可重试的锁失败”语义，调用方按锁失败处理，
        #   不能当成数据损坏；load_error 仍带上诊断，其余只认 load_error 的调用方行为不变。
        return GatewayJsonReadReport({}, _gateway_json_load_error(path, exc, context), lock_busy=True, source_error=exc)
    except (OSError, sqlite3.Error, DataCorruptionError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return GatewayJsonReadReport({}, _gateway_json_load_error(path, exc, context),
                                     transient=_transient_read_failure(exc), source_error=exc)
    check_io_deadline(deadline)
    if isinstance(payload, dict):
        return GatewayJsonReadReport(payload)
    return GatewayJsonReadReport(
        {},
        _gateway_json_load_error(
            path,
            ValueError(f"gateway JSON root is {type(payload).__name__}, expected object"),
            context,
        ),
    )


# 读原件时可视为暂时故障、下次重读可能成功的 errno：I/O 抖动、被打断、忙、内存或描述符耗尽、超时；其余读错误按确定失败处理。
_TRANSIENT_READ_ERRNOS = frozenset({errno.EIO, errno.EINTR, errno.EAGAIN, errno.EBUSY, errno.ENOMEM,
                                    errno.ENFILE, errno.EMFILE, errno.ETIMEDOUT, errno.ENOBUFS})


# LLM: B5A：暂时性只认上面的 errno 与无跟随读取的原子替换竞争（写者正在替换这份原件）；正文损坏、权限、路径校验失败都不是。
# 函数用途: 判断一次原件读取失败是否为暂时性（稍后重读可能成功）。
def _transient_read_failure(exc: BaseException) -> bool:
    from ..io.readonly_sqlite import ProjectionReadUnavailableError

    return (isinstance(exc, BlockingIOError) or getattr(exc, "errno", None) in _TRANSIENT_READ_ERRNOS
            or (isinstance(exc, ProjectionReadUnavailableError) and exc.retryable)
            or (isinstance(exc, nofollow_fs.NoFollowPathError) and exc.transient_open_race))


# LLM: 展示/刷新专用无锁读：一次二进制读完再解析，不取锁、不建 .lock 旁车、热文件缺失时归档只读查询（no_repair），
#   不回填、不重建。只用于写者一律原子替换的记录（读到旧版或新版，不会半截）；解析失败带 load_error 返回，
#   由调用方决定是否退回加锁的 read_json_file_report。事务路径（读后改写）必须继续用加锁读。
# 函数用途: 无副作用地读取一份 Gateway JSON 记录快照。
def read_json_snapshot(path: Path, *, context: str = "gateway.json.snapshot", trusted_root: Path | None = None,
                       deadline: float | None = None, wait_for_archive_index: bool = False) -> GatewayJsonReadReport:
    check_io_deadline(deadline)
    buffered = _read_buffered_active_text(path)
    kept = _kept_files()
    if buffered is not None:
        raw = buffered.encode("utf-8")
    elif kept.active_ref(path) is not None:
        try:
            found = kept.read_with_stat(path)
            raw = None if found is None else found[0]
        except (OSError, sqlite3.Error, ValueError) as exc:
            return GatewayJsonReadReport({}, _gateway_json_load_error(path, exc, context),
                                         lock_busy=isinstance(exc, BlockingIOError),
                                         transient=_transient_read_failure(exc), source_error=exc)
    else:
        path = Path(os.path.abspath(path))
        root = Path(path.anchor) if trusted_root is None else Path(os.path.abspath(trusted_root))
        try:
            parts = path.relative_to(root).parts
            try:
                raw = read_bytes_beneath(root, parts)
            except nofollow_fs.NoFollowPathError as exc:
                # 普通读取只打开一次目录链；仅对安全叶的原子替换交错使用原严格重验。
                if not exc.transient_open_race or not nofollow_fs._supports_dir_fd():
                    raise
                raw = read_bytes_beneath(root, parts, snapshot_retries=2)
        except FileNotFoundError:  # absent: live hot file does not exist; fall through to sealed archive lookup
            raw = None
        except (OSError, ValueError) as exc:
            return GatewayJsonReadReport({}, _gateway_json_load_error(path, exc, context),
                                         lock_busy=isinstance(exc, BlockingIOError),
                                         transient=_transient_read_failure(exc), source_error=exc)
    check_io_deadline(deadline)
    if raw is None:
        archive_budget = {} if deadline is None else {"deadline": deadline}
        if wait_for_archive_index:
            archive_budget["wait_for_index"] = True
        try:
            raw = lookup_gateway_receipt_bytes(path, no_repair=True, **archive_budget)
        except BlockingIOError as exc:
            return GatewayJsonReadReport({}, _gateway_json_load_error(path, exc, context), lock_busy=True,
                                         source_error=exc)
        except (OSError, ValueError, DataCorruptionError) as exc:
            return GatewayJsonReadReport({}, _gateway_json_load_error(path, exc, context),
                                         transient=_transient_read_failure(exc), source_error=exc)
        check_io_deadline(deadline)
        if raw is None:
            return GatewayJsonReadReport({})
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        return GatewayJsonReadReport({}, _gateway_json_load_error(path, exc, context), source_error=exc)
    check_io_deadline(deadline)
    if isinstance(payload, dict):
        return GatewayJsonReadReport(payload)
    error = ValueError(f"gateway JSON root is {type(payload).__name__}, expected object")
    return GatewayJsonReadReport({}, _gateway_json_load_error(path, error, context), source_error=error)


# 函数用途: 按已知 Gateway 队列/response 布局求规范文件所属 Gateway 根，非已知布局返回 None。
def _gateway_receipt_root(path: Path) -> Path | None:
    if path.parent.name == 'responses':
        return path.parent.parent
    if path.parent.parent.name == 'requests' and path.parent.name in ('terminal', 'done', 'failed', 'completed', 'cancelled') or path.parent.name == 'terminal_complete' and path.parent.parent.name == 'projection_state':
        return path.parent.parent.parent
    return None


# LLM: 只由已知Gateway队列/response布局定位同根段库，不扫描其他owner，也不创建缺失根。
# 函数用途: 对已封存的规范文件路径提供精确字节读口。
def lookup_gateway_receipt_bytes(path: Path, *, no_repair: bool = True,
                                 deadline: float | None = None, wait_for_index: bool = False) -> bytes | None:
    path = Path(path)
    root = _gateway_receipt_root(path)
    if root is None:
        return None
    from .owner_retention import lookup_sealed_receipt

    options = {"wait_for_index": True} if wait_for_index else {}
    return lookup_sealed_receipt(
        gateway_paths_from_root(root), str(path.relative_to(root)), no_repair=no_repair, deadline=deadline, **options,
    )


# LLM: Gateway 读取错误沿通用运行错误报告附加目标路径，只构造诊断、不写文件；保持 context 与异常分类供上层识别。
# 函数用途: 为 JSON 读取失败生成包含文件位置的结构化错误。
def _gateway_json_load_error(path: Path, exc: BaseException, context: str) -> dict:
    report = runtime_error_report(exc, context=context)
    report["path"] = str(path)
    if type(code := getattr(exc, "errno", None)) is int:
        report["errno"] = code
    return report


# LLM: Gateway 队列更新以 require_existing 拒绝已移走的记录；会话和协作状态仍可显式创建或更新，不能将两种合同混用。
#   读-改-写整段在同一把锁内完成，落盘走私有原子写（目录 0700、文件 0600、存量宽权限下次写入收紧）。
#   内容去重（E3 返工 / mc4-501）：旧文件存在且能正常解析为对象时，把 updater 结果用与写入原语
#   完全相同的序列化转成文本，与磁盘原文逐字相同才跳过——比较对象是原始文本，不依赖 Python 深度
#   相等（True==1、1.0==1、-0.0==0.0 都会把类型更正误判成"没变"），updater 原地改也不影响比较。
#   跳过还要求磁盘安全状态已与写入后等价（mc4-502）：普通文件、nlink==1、0600、属主为本进程，
#   任一不满足就照常写（存量宽权限文件仍会被收紧）；缺失/损坏/空文件/非对象根照写（保持修复语义）。
#   force_write 供"写动作本身是可观察信号"的调用点显式退回原行为。
# 函数用途: 在 per-path 锁内读改写一个 JSON 文件，落盘走私有原语（0600/0700）；内容与安全状态均未变时跳过写入。
# LLM: 默认仍原阻塞/序列化/锁序；C可显式非阻塞复用原try锁，争用必须报错而不跳过半边提交。
# 函数用途: 在同一原文件事务内可选立即拒绝锁忙，不新增writer或假成功。
# LLM: 可选deadline在读/updater/精确去重后及replace前核；不改原版本验证或CAS，None保持原调用形状。
# 函数用途: 在原JSON锁内更新；短窗过期不启动下一写，已提交事实不回滚。
# LLM: R1在原锁内、updater之前核原header，旧写者遇高代际必须STORE_SCHEMA_NEWER，不允许回写覆盖未来字段。
# 函数用途: 原JSON事务保留原去重与锁序，并在任何业务更新前拒绝不支持的存储代际。
def update_json_file_atomic(
    path: Path,
    updater: Callable[[dict], dict],
    *,
    require_existing: bool = False,
    force_write: bool = False,
    blocking: bool = True,
    deadline: float | None = None,
    commit_scope: Callable[[], AbstractContextManager[None]] | None = None,
) -> dict:
    from .request_ready_index import pending_ready_directory_stamp

    check_io_deadline(deadline)
    ready = ExitStack()
    directory_before = pending_ready_directory_stamp(path)
    kept = _kept_files()
    is_kept = kept.active_ref(path) is not None
    with _locked_json_path(path, blocking=blocking):
        check_io_deadline(deadline)
        current, current_readable, raw_text, read_version = _read_json_dict_unlocked_report(
            path, require_existing=require_existing,
        )
        require_schema_generation(current)
        check_io_deadline(deadline)
        updated = _updated_json_dict(updater, current)
        require_schema_generation(updated)
        check_io_deadline(deadline)
        if (
            not force_write
            and current_readable
            and _serialized_matches(updated, raw_text)
            and (is_kept or _skip_write_is_safe(path, read_version))
        ):
            check_io_deadline(deadline)
            return updated
        options = {} if deadline is None else {"deadline": deadline}
        check_io_deadline(deadline)
        with _ready_projection_scope(path, updated, blocking=blocking, deadline=deadline, after_ready=ready.callback,
                                     directory_before=directory_before):
            _mark_gateway_request_started()
            # 可选提交门只包最后的真实替换；原始读取、严格代次校验及写入去重保持原语义。
            with commit_scope() if commit_scope is not None else nullcontext():
                staged = False
                if is_kept and commit_scope is None:
                    serialized = serialize_private_json_no_newline(updated, sort_keys=True)
                    staged = _stage_active_turn_text(path, serialized)
                if not staged:
                    write_private_json_file_atomic_no_newline_unlocked(path, updated, sort_keys=True, **options)
    ready.close()
    _return_inbox_after_receipt(path, updated)
    return updated


# LLM: 内容去重的最后一步——把 updater 结果用与写入原语完全相同的序列化转成文本，与磁盘原文
#   逐字比较；不能用 Python 深度相等（True==1、1.0==1、-0.0==0.0 会把类型更正误判成"没变"）。
# 函数用途: 判断"若现在写入，落盘字节是否与磁盘现有字节完全相同"。
def _serialized_matches(updated: dict, raw_text: str) -> bool:
    return serialize_private_json_no_newline(updated, sort_keys=True) == raw_text


# LLM: 跳过写入 = 磁盘上不再发生"替换"的副作用，所以必须逐项核对"写入后应有的磁盘状态"现在是否
#   已经成立：替换写入会（a）把叶子换成普通文件（符号链接被替换、不再跟随）、（b）断开硬链接、
#   （c）收紧到 0600、（d）属主变成本进程。全部满足才允许跳过，任一不满足照常写（存量宽权限/被
#   换过的文件仍会被自愈）；lstat 失败按不满足处理（fail-closed）。Windows 没有 os.geteuid，
#   属主项按平台可核对项跳过，其余三项照查。
# 函数用途: 判断磁盘上的 JSON 文件是否已处于"私有原子写之后"的等价状态，允许跳过重写。
def _skip_write_is_safe(path: Path, read_version: os.stat_result | None) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if read_version is None or _json_file_version(info) != _json_file_version(read_version):
        return False
    if not stat.S_ISREG(info.st_mode):  # 符号链接/非常规文件：写入会替换成普通文件
        return False
    if info.st_nlink != 1:  # 硬链接：写入会断开
        return False
    if stat.S_IMODE(info.st_mode) != 0o600:  # 宽权限：写入会收紧
        return False
    euid_getter = getattr(os, "geteuid", None)
    if euid_getter is not None and info.st_uid != euid_getter():  # 属主非本进程：写入会改属主
        return False
    return True


# LLM: 内容去重需要区分"合法旧内容"与"缺失/损坏/非对象"：只有前者能作为跳过写入的依据，
#   后者必须照常写回（修复语义）。按bytes解码保留CRLF，避免通用换行把不同字节误判相同；非法 UTF-8 与旧行为
#   一致地上抛，不在此处吞掉。
#   首先nonblocking/nofollow打开并核实FD普通文件，最多1MiB；超限或特殊文件拒写，不能以缺失降级覆盖未知header。
# 函数用途: 有界读回路径上的 JSON 对象、是否"存在且可正常解析为对象"，以及磁盘原文。
def _read_json_dict_unlocked_report(
    path: Path, *, require_existing: bool = False,
) -> tuple[dict, bool, str, os.stat_result | None]:
    buffered = _read_buffered_active_text(path)
    kept = _kept_files()
    if buffered is not None or kept.active_ref(path) is not None:
        if buffered is not None:
            raw_text = buffered
        else:
            try:
                raw_text = kept.read(path).decode("utf-8")
            except FileNotFoundError:  # absent: missing kept JSON returns empty baseline unless require_existing
                if require_existing:
                    raise FileNotFoundError(path) from None
                return {}, False, "", None
        try:
            current = json.loads(raw_text)
        except json.JSONDecodeError:  # absent: corrupt kept JSON falls back to empty baseline for rewrite
            return {}, False, "", None
        if not isinstance(current, dict):
            return {}, False, raw_text, None
        return current, True, raw_text, None
    after: os.stat_result | None = None
    raw_text = ""
    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_BINARY)
    except FileNotFoundError:  # absent: missing target JSON yields empty baseline unless require_existing
        if require_existing:
            raise FileNotFoundError(path) from None
        return {}, False, "", None
    except OSError:
        if require_existing and not path.is_file():
            raise FileNotFoundError(path) from None
        raise
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            if require_existing:
                raise FileNotFoundError(path)
            raise ValueError('gateway JSON target is not a regular file')
        if before.st_size > GATEWAY_RECORD_MAX_BYTES:
            raise ValueError('gateway JSON header exceeds bounded read limit')
        real_before = directory_real_path(fd)
        target_len = int(before.st_size) + 1
        chunks: list[bytes] = []
        total = 0
        while total < target_len:
            piece = os.read(fd, target_len - total)
            if not piece:
                break
            chunks.append(piece)
            total += len(piece)
        raw = chunks[0] if len(chunks) == 1 else b"".join(chunks)
        if len(raw) > GATEWAY_RECORD_MAX_BYTES:
            raise ValueError('gateway JSON header exceeds bounded read limit')
        raw_text = raw.decode('utf-8')
        after = os.fstat(fd)
        if _json_file_version(before) != _json_file_version(after):
            raise ValueError('gateway JSON source changed during header read')
        if after.st_nlink != 1 or real_before is None or directory_real_path(fd) != real_before:
            if after.st_nlink == 0 or _json_file_version(after) != _json_file_version(os.lstat(path)):
                raise ValueError('gateway JSON source changed during header read')
    finally:
        os.close(fd)
    try:
        current = json.loads(raw_text)
    except json.JSONDecodeError:  # keep: malformed existing JSON returns unreadable flag with observed stat
        return {}, False, "", after
    if not isinstance(current, dict):
        return {}, False, raw_text, after
    return current, _json_file_version(before) == _json_file_version(after), raw_text, after


# LLM: 该观测只决定能否省略原写；不授予跨进程事务权，实际写仍由原path锁和原子替换约束。
#   Windows 的 CPython 3.12+ 中 os.fstat 的 st_ctime 是 ChangeTime，os.stat/os.lstat 却沿用 CreationTime（复制自
#   st_birthtime），FD 与路径两次观察的 st_ctime 不同源；该平台改取两边同源的 st_birthtime_ns（3.11 无此字段，
#   其 st_ctime 两边本就同为创建时间）。POSIX 仍比较 st_ctime_ns，不放宽原比较。
# 函数用途: 比较读取时与跳写前的同一文件版本，发现外部替换或原位修改就照常写回。
def _json_file_version(info: os.stat_result) -> tuple[int, ...]:
    changed = getattr(info, "st_birthtime_ns", info.st_ctime_ns) if os.name == "nt" else info.st_ctime_ns
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, changed)


# LLM: Gateway updater 在当前字典的浅副本上执行，必须返回 dict；此辅助函数不落盘，但回调自身副作用仍由调用方负责。
# 函数用途: 调用 JSON 更新器并检查返回类型，避免将非对象写成队列状态。
def _updated_json_dict(updater: Callable[[dict], dict], current: dict) -> dict:
    updated = updater(dict(current))
    if not isinstance(updated, dict):
        raise TypeError("update_json_file_atomic updater must return dict")
    return updated


class GatewayLockDeadlineExpired(BlockingIOError):
    """请求共享的 Gateway 锁等待预算已耗尽。"""

    error_code = "GATEWAY_LOCK_BUSY"
    effect_outcome = "not_started"

    def __init__(self, message: str = "gateway request lock deadline expired"):
        super().__init__(message)
        if gateway_request_effect_started():
            self.effect_outcome = "unknown"


@dataclass(frozen=True, slots=True)
class GatewayHTTPEffectReference:
    kind: Literal["control", "input", "request"]
    identifier: str
    reconciliation_owner: str = ""


@dataclass
class _GatewayRequestDeadline:
    deadline: float
    owner_thread: int
    http: bool = False
    started: bool = False
    response_committed: bool = False
    cleanup: bool = False
    effect_reference: GatewayHTTPEffectReference | None = None
    post_action_commit_deadline: float | None = None
    post_action_commit_seconds: float | None = None
    slow_action_commit_seconds: float | None = None


_REQUEST_DEADLINE: ContextVar[_GatewayRequestDeadline | None] = ContextVar("gateway_request_deadline", default=None)
_GATEWAY_LOCK_DEPTH: ContextVar[int] = ContextVar("gateway_lock_depth", default=0)


def _gateway_request_deadline() -> _GatewayRequestDeadline | None:
    record = _REQUEST_DEADLINE.get()
    if record is not None and record.owner_thread == threading.get_ident():
        return record
    return None


@contextmanager
def gateway_request_deadline_scope(seconds: float, *, http: bool = False, enqueued_at: float | None = None,
                                   cleanup: bool = False):
    """沿用已有 HTTP 截止点。新线程不会继承其它线程的等待预算。"""
    existing = _gateway_request_deadline()
    if http and existing is not None and existing.http and not existing.response_committed:
        yield existing
        return
    start = time.monotonic() if enqueued_at is None else enqueued_at
    record = _GatewayRequestDeadline(start + max(0.0, float(seconds)), threading.get_ident(), http, cleanup=cleanup)
    token = _REQUEST_DEADLINE.set(record)
    try:
        with bind_retry_remaining(gateway_request_remaining_seconds):
            yield record
    finally:
        _REQUEST_DEADLINE.reset(token)


@contextmanager
def gateway_stop_lock_scope(deadline: float):
    """停止共享单个单调截止点；原 HTTP 操作身份、后台清理期限不变。"""
    record = _gateway_request_deadline()
    if record is None or not record.http or record.cleanup:
        yield
        return
    previous = record.deadline, record.post_action_commit_deadline
    record.deadline = record.post_action_commit_deadline = deadline
    try:
        yield
    finally:
        record.deadline, record.post_action_commit_deadline = previous


def gateway_request_remaining_seconds() -> float | None:
    record = _gateway_request_deadline()
    if record is None or (not (record.http or record.cleanup) and record.started):
        return None
    if record.post_action_commit_deadline is not None:
        return max(0.0, record.post_action_commit_deadline - time.monotonic())
    if record.slow_action_commit_seconds is not None:
        commit_deadline = time.monotonic() + record.slow_action_commit_seconds
        record.post_action_commit_deadline = commit_deadline
        return max(0.0, commit_deadline - time.monotonic())
    return max(0.0, record.deadline - time.monotonic())


def _resolve_post_action_commit_seconds(
    seconds: float | None = None,
    *,
    config: object | None = None,
) -> float:
    raw = seconds if seconds is not None else (
        getattr(config, "gateway_http_queue_timeout_seconds", None) if config is not None else None
    )
    if raw is None:
        from ..settings.config import AgentConfig

        raw = AgentConfig.__dataclass_fields__["gateway_http_queue_timeout_seconds"].default
    return max(0.0, float(raw))


@contextmanager
def gateway_terminal_cleanup_scope(*, deadline: float | None = None):
    """原终答落盘后，给写前登记和终态提交同一个独立期限，并在独立的收尾取消域里运行。

    S1-3：业务停止不再打断已留存终答的结算；2 s 期限仍是唯一上界，attempt 围栏由调用方原样持有。"""
    from ..concurrency.interrupt import interrupt_shield

    options = {} if deadline is None else {"enqueued_at": deadline}
    with gateway_request_deadline_scope(2.0 if deadline is None else 0.0, cleanup=True, **options) as record, interrupt_shield():
        yield record


@contextmanager
def gateway_post_action_commit_scope(
    seconds: float | None = None,
    *,
    config: object | None = None,
    action_committed: bool = False,
):
    """为后置元数据/检查点/索引提交启用一个独立且严格单调递减的有界短期限。

    默认仍核对初始 HTTP 截止；只有已经确认主操作提交的调用方才可在初始期限后进入。
    整个提交段共享同一单调截止时间，退出时同步刷新外层 HTTP 收尾回执期限。"""
    record = _gateway_request_deadline()
    if record is None or not record.http:
        yield record
        return
    if not action_committed and record.slow_action_commit_seconds is None and time.monotonic() >= record.deadline:
        raise GatewayLockDeadlineExpired()
    if seconds is None and config is None:
        seconds = record.post_action_commit_seconds
    budget = _resolve_post_action_commit_seconds(seconds, config=config)
    commit_deadline = time.monotonic() + budget
    previous = record.post_action_commit_deadline
    record.post_action_commit_deadline = commit_deadline
    try:
        yield record
    finally:
        record.post_action_commit_deadline = previous
        record.deadline = max(record.deadline, commit_deadline)


@contextmanager
def gateway_slow_control_action_scope(
    commit_seconds: float | None = None,
    *,
    config: object | None = None,
):
    """包裹可能超过初始 HTTP 入队期限的慢同步控制动作（如手动 /compact 摘要或插件命令）。

    进入前仍严格核对初始 HTTP 截止；进入后将外层入队截止与后置提交阶段解耦，
    每次实际提交锁或重试循环均获得基于配置派生的单调递减有界短期限，退出时刷新外层收尾回执期限。"""
    record = _gateway_request_deadline()
    if record is None or not record.http:
        yield record
        return
    if time.monotonic() >= record.deadline:
        raise GatewayLockDeadlineExpired()
    budget = _resolve_post_action_commit_seconds(commit_seconds, config=config)
    previous_slow = record.slow_action_commit_seconds
    previous_deadline = record.post_action_commit_deadline
    record.slow_action_commit_seconds = budget
    try:
        yield record
    finally:
        record.slow_action_commit_seconds = previous_slow
        record.post_action_commit_deadline = previous_deadline
        record.deadline = max(record.deadline, time.monotonic() + budget)


@contextmanager
def _scoped_commit_deadline(armed: _GatewayRequestDeadline):
    if armed.post_action_commit_deadline is not None or armed.slow_action_commit_seconds is None:
        yield armed
        return
    commit_deadline = time.monotonic() + armed.slow_action_commit_seconds
    armed.post_action_commit_deadline = commit_deadline
    try:
        yield armed
    finally:
        armed.post_action_commit_deadline = None


def _effective_request_lock_deadline(armed: _GatewayRequestDeadline) -> float:
    if armed.post_action_commit_deadline is not None:
        return armed.post_action_commit_deadline
    if armed.slow_action_commit_seconds is not None:
        commit_deadline = time.monotonic() + armed.slow_action_commit_seconds
        armed.post_action_commit_deadline = commit_deadline
        return commit_deadline
    return armed.deadline


def gateway_cleanup_deadline() -> float | None:
    record = _gateway_request_deadline()
    return record.deadline if record is not None and record.cleanup else None


def _armed_request_deadline() -> _GatewayRequestDeadline | None:
    record = _gateway_request_deadline()
    if record is None or (not (record.http or record.cleanup) and (record.started or _GATEWAY_LOCK_DEPTH.get() > 0)):
        return None
    return record


def gateway_request_effect_started() -> bool:
    record = _gateway_request_deadline()
    return record is not None and record.started


def bind_gateway_http_effect_reference(reference: GatewayHTTPEffectReference) -> None:
    record = _gateway_request_deadline()
    if record is not None and record.http:
        current = record.effect_reference
        if current is not None and (current.kind, current.identifier) != (reference.kind, reference.identifier):
            # 同请求中顺带更新的另一条记录不能取代原 HTTP 操作身份。
            return
        if current is None or reference.reconciliation_owner:
            record.effect_reference = reference
        if reference.reconciliation_owner:
            record.started = True


def gateway_http_effect_reference() -> GatewayHTTPEffectReference | None:
    record = _gateway_request_deadline()
    return record.effect_reference if record is not None else None


def gateway_request_response_committed() -> None:
    # SSE 发布首帧后可以为独立读操作开新预算。普通 handler 仍受原截止点约束。
    record = _gateway_request_deadline()
    if record is not None and record.http:
        record.response_committed = True


def _mark_gateway_request_started() -> None:
    # 写前变更登记及原子替换都可能在报错前留下 durable 效果，由原事务负责收尾。
    record = _gateway_request_deadline()
    if record is not None:
        record.started = True


# LLM: 层数只记在当前上下文，进出成对；用于区分最外层首锁与事务内嵌套锁。
# 函数用途: 在持锁期间把当前上下文的 Gateway 锁层数加一。
@contextmanager
def _held_gateway_lock():
    token = _GATEWAY_LOCK_DEPTH.set(_GATEWAY_LOCK_DEPTH.get() + 1)
    try:
        yield
    finally:
        _GATEWAY_LOCK_DEPTH.reset(token)


# HTTP 在取锁前核同一截止点，派发候选保留一次无争用试锁。
# 每轮都走原线程锁、flock 和 inode 校验，失败时两层锁均已归还。
@contextmanager
def _deadline_bounded_transition(path: Path, category, armed: _GatewayRequestDeadline):
    deadline = _effective_request_lock_deadline(armed)
    delay = 0.001
    while True:
        _check_http_lock_deadline(armed, deadline)
        with try_locked_file_transition(path, category=category) as acquired:
            if acquired:
                _check_http_lock_deadline(armed, deadline)
                yield
                return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise GatewayLockDeadlineExpired()
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, 0.016)


def _check_http_lock_deadline(armed: _GatewayRequestDeadline, deadline: float | None = None) -> None:
    limit = armed.deadline if deadline is None else deadline
    if armed.http and time.monotonic() >= limit:
        raise GatewayLockDeadlineExpired()


# 私有 JSON 写锁有争用时使用请求原截止点；锁内沿原原子写与清理合同。
@contextmanager
def _private_json_lock(path: Path, *, blocking: bool = True):
    armed = _armed_request_deadline() if blocking else None
    if armed is None:
        with locked_private_json_path(path, blocking=blocking), _held_gateway_lock():
            yield
        return
    with _scoped_commit_deadline(armed):
        deadline = _effective_request_lock_deadline(armed)
        _check_http_lock_deadline(armed, deadline)
        with ExitStack() as held:
            try:
                held.enter_context(locked_private_json_path(path, blocking=False))
            except BlockingIOError:
                try:
                    held.enter_context(locked_private_json_path(path, deadline_s=deadline))
                except BlockingIOError as error:
                    raise GatewayLockDeadlineExpired() from error
            _check_http_lock_deadline(armed, deadline)
            held.enter_context(_held_gateway_lock())
            yield


# HTTP 内外层阻塞锁共享绝对截止。出错时沿既有 receipt/恢复账本收尾。
@contextmanager
def _locked_json_path(path: Path, *, blocking: bool = True, category=None):
    from ..concurrency.lock_order import category_for_path, check_order, ordered_lock

    if _kept_files().active_ref(path) is not None or (
        len(path.parts) >= 3
        and path.parts[-2] in ("turn_transitions", "terminal_replays")
        and _kept_files().is_enabled(Path(*path.parts[:-2]), scope="gateway")
    ):
        handle = path_thread_lock(path)
        level = category_for_path(path, category)
        armed = _armed_request_deadline() if blocking else None
        if armed is None:
            with ordered_lock(level, handle.lock, blocking=blocking, observed_path=path) as acquired:
                if not acquired:
                    raise BlockingIOError("original_file_transition_busy")
                with _held_gateway_lock(), _kept_files().locked_path_scope(path):
                    yield
            return
        with _scoped_commit_deadline(armed):
            deadline = _effective_request_lock_deadline(armed)
            _check_http_lock_deadline(armed, deadline)
            with ordered_lock(level, handle.lock, blocking=True, observed_path=path, deadline_s=deadline) as acquired:
                if not acquired:
                    raise GatewayLockDeadlineExpired()
                _check_http_lock_deadline(armed, deadline)
                with _held_gateway_lock(), _kept_files().locked_path_scope(path):
                    yield
        return
    if not blocking:
        with try_locked_file_transition(path, category=category) as acquired:
            if not acquired:
                raise BlockingIOError("original_file_transition_busy")
            yield
        return
    armed = _armed_request_deadline()
    handle = path_thread_lock(path)
    if armed is not None:
        with _scoped_commit_deadline(armed):
            if armed.http:
                # 重试型 try-lock 会等待，必须保留原阻塞路径的锁序检查。
                check_order(category_for_path(path, category), id(handle.lock), try_acquire=False)
            with _deadline_bounded_transition(path, category, armed):
                yield
        return
    level = category_for_path(path, category)
    with ordered_lock(level, handle.lock):
        with _locked_file_path(path, level), _held_gateway_lock():
            yield


# LLM: 默认仍原阻塞/序列化/锁序；C可显式非阻塞复用原try锁，争用必须报错而不跳过半边提交。
# 函数用途: 在同一原文件事务内可选立即拒绝锁忙，不新增writer或假成功。
@contextmanager
def locked_file_transition(path: Path, *, blocking: bool = True, category=None):
    """Serialize a logical transition spanning more than one durable file.

    The JSON helpers make one file atomic.  Conversation steer/stop/complete must
    order a task-link transition and its guidance ledger together, so they share a
    dedicated lock path through this small public boundary.
    """
    with _locked_json_path(path, blocking=blocking, category=category):
        yield


@contextmanager
def try_existing_file_transition_at(directory_fd: int, path: Path):
    """维护借用原sidecar inode，不建锁；目录FD固定后不重走可能被替换的祖先。"""
    thread_handle = path_thread_lock(path)
    if not thread_handle.lock.acquire(blocking=False):
        yield False
        return
    handle, acquired = None, False
    try:
        name = path.name + ".lock"
        try:
            descriptor = os.open(name, os.O_RDWR | os.O_NOFOLLOW | _O_NONBLOCK, dir_fd=directory_fd)
        except FileNotFoundError:  # absent: missing sidecar means no existing transition lock to borrow
            yield False
            return
        handle = _LockDescriptorHandle(descriptor)
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            yield False
            return
        acquired = _try_flock_exclusive(handle)
        yield bool(acquired and _descriptor_matches_lock_path(handle.fileno(), path.with_name(name), directory_fd=directory_fd))
    finally:
        try:
            _release_transition_file_handle(handle, acquired)
        finally:
            thread_handle.lock.release()


# LLM: Gateway 只读状态探测不能排队等待供应商 IO；返回 False 时无修改权，只能保留或重放已有原子回执。
#   common包装强引用覆盖整个等待/释放窗口，OS句柄关闭异常也必须归还线程锁。取得期间计入 Gateway 锁层数（嵌套取锁不受请求截止约束）。
# 函数用途: 尝试领取逻辑文件事务锁，锁正被使用时立即返回 False 而不是阻塞。
@contextmanager
def try_locked_file_transition(path: Path, *, category=None, create: bool = True):
    from ..concurrency.lock_order import (
        category_for_path,
        lock_wait_start,
        note_acquired,
        note_released,
        record_lock_timing,
    )

    handle = path_thread_lock(path)
    level = category_for_path(path, category)
    thread_started = lock_wait_start("thread")
    if not handle.lock.acquire(blocking=False):
        record_lock_timing(level, "thread", thread_started, None)
        yield False
        return
    thread_acquired = time.monotonic_ns() if thread_started is not None else None
    is_kept_turn_lock = (
        len(path.parts) >= 3
        and path.parts[-2] in ("turn_transitions", "terminal_replays")
        and _kept_files().is_enabled(Path(*path.parts[:-2]), scope="gateway")
    )
    if _kept_files().active_ref(path) is not None or is_kept_turn_lock:
        record_lock_timing(level, "thread", thread_started, thread_acquired)
        try:
            if not is_kept_turn_lock and not create and not _kept_files().exists(path):
                yield False
                return
            note_acquired(level, id(handle.lock), try_acquire=True)
            try:
                with _held_gateway_lock():
                    yield True
            finally:
                note_released(id(handle.lock))
        finally:
            handle.lock.release()
        return
    file_started = lock_wait_start("file")
    file_acquired = None
    file_handle = None
    os_lock_acquired = False
    tracked = False
    try:
        try:
            file_handle = _open_lock_handle(path) if create else _open_existing_lock_handle(path.with_name(path.name + ".lock"))
        except FileNotFoundError:
            if create:
                raise
            yield False
            return
        os_lock_acquired = _try_flock_exclusive(file_handle)
        if not os_lock_acquired:
            yield False
            return
        # LLM: 锁文件可能刚被孤儿清理器换掉：身份不符说明拿到的不是当前锁文件的锁，探测不能获得授权
        #   （fail-closed）；按"没拿到"返回，让调用方保留原事实。
        if not _lock_handle_matches_path(file_handle, path.with_name(path.name + ".lock")):
            yield False
            return
        file_acquired = time.monotonic_ns() if file_started is not None else None
        note_acquired(level, id(handle.lock), try_acquire=True)
        tracked = True
        with _held_gateway_lock():
            yield True
    finally:
        try:
            try:
                if tracked:
                    try:
                        _unlink_retired_turn_sidecar(path, file_handle)
                    finally:
                        note_released(id(handle.lock))
            finally:
                _release_transition_file_handle(file_handle, os_lock_acquired)
        finally:
            handle.lock.release()
            record_lock_timing(level, "file", file_started, file_acquired)
            record_lock_timing(level, "thread", thread_started, thread_acquired)


# LLM: 先释放可能已取得的 OS 排他锁，再确保关闭底层锁文件描述符；任一步异常都不吞掉调用方归还线程锁。
# 函数用途: 安全解锁并关闭非阻塞文件事务探测的 OS 锁文件句柄。
def _release_transition_file_handle(file_handle, os_lock_acquired: bool) -> None:
    if file_handle is None:
        return
    try:
        if os_lock_acquired:
            _flock_unlock(file_handle)
    finally:
        file_handle.close()


@dataclass(slots=True)
class _TurnLockScope:
    paths: GatewayPaths
    request_id: str
    transition: Path
    owner_thread: int
    retired_pending: bool = False


@dataclass(slots=True)
class _LockRetirement:
    lifecycle: object
    sources: dict | None
    pending: list[Callable[[], None]] = field(default_factory=list)


_DRAINED_LOCK_LIFECYCLES: dict[Path, _LockRetirement] = {}
_TURN_LOCK = ContextVar("gateway_turn_lock", default=None)
_TERMINAL_REPLAY_HELD = threading.local()
_TURN_BIRTH_GATES = tuple(threading.Lock() for _ in range(256))


class _RetiredTurnSidecar(RuntimeError):
    pass


def gateway_lock_retirement_scope(paths: GatewayPaths, lifecycle, *, recheck_inventory=None):
    """直接接班时一旦登记待核清单就启动复核。"""
    return _lock_retirement_scope(paths, lifecycle, recheck_inventory, start_gateway_lock_inventory)


def gateway_startup_retirement_scope(paths: GatewayPaths, lifecycle, *, recheck_inventory):
    """启动阶段只登记清单；本代就绪后才由宿主显式启动复核。"""
    _kept_files().enable_gateway_on_startup(paths.root)
    return _lock_retirement_scope(paths, lifecycle, recheck_inventory, None)


@contextmanager
def _lock_retirement_scope(paths: GatewayPaths, lifecycle, recheck_inventory,
                           on_pending: Callable[[GatewayPaths, object], None] | None):
    """复用原启动锁和上代完整停机事实，限定进程内清退权限的存活窗口。"""
    from .daemon_metadata import process_identity_is_live
    from .gateway_state_bounds import GATEWAY_STATE_MAX_BYTES
    from .standalone_lifecycle import StandaloneLifecycle

    root = Path(os.path.abspath(paths.root))
    if type(lifecycle) is not StandaloneLifecycle:
        raise ValueError("gateway_lock_retirement_requires_original_standalone_lifecycle")
    lifecycle.require_held()
    if lifecycle.path != root / "coordinator.lock":
        raise ValueError("gateway_lock_retirement_scope_mismatch")
    def read_state():
        return nofollow_fs.read_bytes_snapshot_beneath(
            root, (paths.state.name,), max_bytes=GATEWAY_STATE_MAX_BYTES, require_dir_fd=True)

    try:
        original = read_state()
        state = json.loads(original.content) if original is not None else {}
    except (OSError, ValueError):
        yield False
        return
    fact = state.get("standalone_stop") if isinstance(state, dict) else None
    if not isinstance(fact, dict):
        yield False
        return
    identity = fact.get("process_identity")
    cleanup, sources = fact.get("cleanup"), fact.get("sources")
    deferred = (
        recheck_inventory is not None and sources is None and fact.get("model_calls_drained") is True
        and fact.get("blockers") == [{"reason": "stop_inventory_deadline", "ref": "canonical_sources"}]
    )
    pending_sessions = (deferred and isinstance(cleanup, dict)
                        and cleanup.get("background_session_scan_deferred") is True
                        and "surviving_background_sessions" in cleanup and cleanup["surviving_background_sessions"] is None)
    proved = (
        fact.get("schema_version") == STANDALONE_STOP_SCHEMA
        and fact.get("root") == str(paths.root)
        and fact.get("started_at") == state.get("started_at")
        and fact.get("status") == state.get("status") == "stopped"
        and ("worker_count" not in state or type(state["worker_count"]) is int and state["worker_count"] == 0)
        and type(state.get("exit_code")) is int and state["exit_code"] == 0
        and fact.get("termination_kind") == state.get("termination_kind")
        and fact.get("termination_kind") in NORMAL_STOP_KINDS
        and isinstance(cleanup, dict) and cleanup.get("drain_complete") is True
        and cleanup.get("alive_threads") == []
        and (pending_sessions or (type(cleanup.get("surviving_background_sessions")) is int
                                  and cleanup["surviving_background_sessions"] == 0))
        and (deferred or (fact.get("blockers") == [] and _complete_stop_sources(sources)))
        and isinstance(identity, dict) and identity == state.get("process_identity")
        and type(identity.get("pid")) is int and identity["pid"] == state.get("pid")
        and identity["pid"] != os.getpid() and process_identity_is_live(identity) is False
    )
    if not proved:
        yield False
        return
    lifecycle.require_held()
    try:
        current = read_state()
        unchanged = (
            current is not None and original is not None
            and current.content == original.content
            and current.parents == original.parents
            and os.path.samestat(current.stat, original.stat)
            and current.stat.st_ctime_ns == original.stat.st_ctime_ns
        )
    except (OSError, ValueError):
        unchanged = False
    if not unchanged:
        yield False
        return
    scope = _LockRetirement(lifecycle, sources)
    _DRAINED_LOCK_LIFECYCLES[root] = scope
    try:
        if deferred:
            # 接班过程不等全库盘点。结果只写本次作用域对象，迟到的结果不能向新一代授予权限。
            def verify():
                sources = recheck_inventory(fact.get("home"))
                if not _complete_stop_sources(sources):
                    return
                # 旧代未盘点不等于没有后台会话。必须等同根双读核清全部原生终态后才授予本代清退权。
                count = sources.get("surviving_background_sessions")
                if pending_sessions and (type(count) is not int or count != 0):
                    return
                if _retirement_scope(paths) is scope:
                    scope.sources = sources

            scope.pending.append(verify)
            if on_pending is not None:
                on_pending(paths, lifecycle)
        yield not deferred
    finally:
        _DRAINED_LOCK_LIFECYCLES.pop(root, None)
        scope.pending.clear()


def start_gateway_lock_inventory(paths: GatewayPaths, lifecycle) -> None:
    """本代持锁且确有待复核项才允许启动一次。提前退出或线程不可用都不授予清退权。"""
    scope = _retirement_scope(paths)
    if scope is None or scope.lifecycle is not lifecycle:
        return
    try:
        verify = scope.pending.pop()
    except IndexError:
        return
    try:
        threading.Thread(target=verify, name="gateway-stop-inventory", daemon=True).start()
    except RuntimeError as exc:
        logging.getLogger(__name__).warning(
            "STOP_INVENTORY_NOT_STARTED error_type=%s lock_retirement=disabled next_action=next_normal_stop",
            type(exc).__name__,
        )


def _complete_stop_sources(sources):
    return (isinstance(sources, dict) and type(sources.get("open_model_calls")) is int
            and sources["open_model_calls"] == 0
            and isinstance(sources.get("digest"), str) and len(sources["digest"]) == 64
            and all(digit in "0123456789abcdef" for digit in sources["digest"]))


def _retirement_scope(paths):
    scope = _DRAINED_LOCK_LIFECYCLES.get(Path(os.path.abspath(paths.root)))
    if scope is None:
        return None
    try:
        scope.lifecycle.require_held()
    except (RuntimeError, OSError):
        return None
    return scope


def gateway_lock_writers_drained(paths: GatewayPaths) -> bool:
    scope = _retirement_scope(paths)
    return scope is not None and scope.sources is not None


def _committed_turn_archive_wait_deadline() -> float | None:
    # 停机清理阶段不阻塞；其余路径沿原请求剩余时间或短有界窗口等待后台迁移释放段索引写锁。
    if gateway_cleanup_deadline() is not None:
        return None
    remaining = gateway_request_remaining_seconds()
    if remaining is not None and remaining <= 0:
        return None
    return time.monotonic() + (1.0 if remaining is None else min(remaining, 1.0))


def _committed_turn(paths, request_id):
    if Path(request_id).name != request_id or "/" in request_id or "\\" in request_id:
        return None
    archive_deadline = _committed_turn_archive_wait_deadline()
    archive_options = (
        {"deadline": archive_deadline, "wait_for_archive_index": True}
        if archive_deadline is not None
        else {}
    )
    try:
        report = read_json_snapshot(paths.terminal / f"{request_id}.json", trusted_root=paths.root, **archive_options)
    except BlockingIOError as exc:
        raise BlockingIOError("gateway_turn_terminal_coverage_unavailable") from exc
    if report.load_error:
        raise BlockingIOError("gateway_turn_terminal_coverage_unavailable")
    row = report.payload
    if (row.get("id") == request_id and row.get("schema_version") == "gateway_terminal_request.v1"
            and row.get("turn_phase") == "closed"):
        return row
    return None


def _turn_transition_path(paths: GatewayPaths, request_id: str) -> Path:
    turn_id = str(request_id or "").strip()
    if not turn_id:
        raise ValueError("gateway turn transition requires request_id")
    digest = hashlib.sha256(turn_id.encode("utf-8")).hexdigest()
    return paths.root / "turn_transitions" / f"{digest}.transition"


def _turn_birth_gate(transition):
    return _TURN_BIRTH_GATES[int(transition.name[:2], 16)]


def _unlink_legacy_turn_sidecar_if_present(paths: GatewayPaths, transition: Path) -> bool:
    """kept 根上不再创建新的 .transition.lock，但升级残留的旧前代锁在排空后仍核验并清除。"""
    lock_path = transition.with_name(transition.name + ".lock")
    try:
        with _turn_birth_gate(transition):
            directory = open_directory_beneath(paths.root, ("turn_transitions",), require_dir_fd=True)
            try:
                try:
                    descriptor = os.open(lock_path.name, os.O_RDWR | _O_NOFOLLOW | _O_NONBLOCK, dir_fd=directory)
                except FileNotFoundError:  # absent: no legacy transition lock sidecar exists on disk
                    return False
                handle = _LockDescriptorHandle(descriptor)
                acquired = False
                try:
                    opened = os.fstat(handle.fileno())
                    if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                        return False
                    acquired = _try_flock_exclusive(handle)
                    if not acquired or not _descriptor_matches_lock_path(handle.fileno(), lock_path, directory_fd=directory):
                        return False
                    os.unlink(lock_path.name, dir_fd=directory)
                    return True
                finally:
                    _release_transition_file_handle(handle, acquired)
            finally:
                os.close(directory)
    except OSError:  # keep: preserve legacy sidecar on contention or fs error for next retirement pass
        return False


def retire_gateway_turn_transition(paths: GatewayPaths, request_id: str) -> bool:
    turn = _TURN_LOCK.get()
    if (turn is None or turn.paths != paths or turn.request_id != request_id or turn.owner_thread != threading.get_ident()
            or not gateway_lock_writers_drained(paths)):
        return False
    try:
        row = _committed_turn(paths, request_id)
    except BlockingIOError:  # keep: archive index busy means terminal coverage cannot be confirmed yet
        return False
    if not row or not gateway_terminal_references_drained(paths, request_id, row):
        return False
    if _kept_files().is_enabled(paths.root, scope="gateway"):
        return _unlink_legacy_turn_sidecar_if_present(paths, turn.transition)
    turn.retired_pending = True
    return True


def gateway_terminal_references_drained(paths: GatewayPaths, request_id: str, row: dict) -> bool:
    """终态、原输入引用及尚待处理责任分别核证；错误和未知均保留。"""
    if not gateway_lock_writers_drained(paths):
        return False
    if (row.get("status") not in {"cancelled", "completed", "done", "failed", "interrupted", "work_pending"}
            or any(row.get(key) for key in ("execution_unknown", "replay_pending", "outbox_pending",
                                           "delivery_pending", "unconsumed"))
            or any(gateway_record_exists(folder / f"{request_id}.json") for folder in (paths.inbox, paths.processing))):
        return False
    return gateway_turn_input_refs_absent(paths, request_id)


# LLM: 只读同一请求的既有输入索引，读取失败不代表无欠账；既不授权停机扫锁，也不建目录。
# 函数用途: 判断这个回合是否已没有输入引用，供原维护门和已结回合共同使用。
def gateway_turn_input_refs_absent(paths: GatewayPaths, request_id: str) -> bool:
    digest = hashlib.sha256(request_id.encode("utf-8")).hexdigest()
    try:
        descriptor = open_directory_beneath(paths.root, ("input_receipts", "by_turn", digest), require_dir_fd=True)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        with os.scandir(descriptor) as refs:
            return next(refs, None) is None
    except OSError:
        return False
    finally:
        os.close(descriptor)


def _unlink_retired_turn_sidecar(path, handle) -> None:
    turn = _TURN_LOCK.get()
    if (turn is None or turn.transition != path or not turn.retired_pending or turn.owner_thread != threading.get_ident()
            or not gateway_lock_writers_drained(turn.paths)):
        return
    try:
        with _turn_birth_gate(path):
            directory = open_directory_beneath(turn.paths.root, ("turn_transitions",), require_dir_fd=True)
            try:
                lock_path = path.with_name(path.name + ".lock")
                if _descriptor_matches_lock_path(handle.fileno(), lock_path, directory_fd=directory):
                    os.unlink(lock_path.name, dir_fd=directory)
            finally:
                os.close(directory)
    except OSError:
        return  # 保留原 sidecar，后续同一终态维护片重验。


def _retired_replay_transition_path(transition):
    # 封存后仅允许幂等重读/补交，固定条带不再为迟到回合创建每请求锁。
    return transition.parent.parent / "terminal_replays" / f"{transition.name[:2]}.transition"


@contextmanager
def _terminal_replay_transition(path: Path, request_id: str, *, blocking: bool):
    from ..concurrency.lock_order import LockLevel

    held = getattr(_TERMINAL_REPLAY_HELD, "stack", ())
    identity = (path, request_id)
    if identity in held:
        yield False
        return
    with ExitStack() as stack:
        if any(stripe == path for stripe, _request in held):
            # 同线程的不同退役请求命中同一条带时，共用已经持有的原 inode。
            acquired = True
        elif blocking and _GATEWAY_LOCK_DEPTH.get() == 0:
            stack.enter_context(locked_file_transition(path, category=LockLevel.T))
            acquired = True
        else:
            # 条带碰撞可能改变两请求的锁序；嵌套时不可等待其它条带。
            acquired = stack.enter_context(try_locked_file_transition(path, category=LockLevel.T))
        if not acquired:
            yield False
            return
        _TERMINAL_REPLAY_HELD.stack = (*held, identity)
        try:
            yield True
        finally:
            _TERMINAL_REPLAY_HELD.stack = held


def _enter_gateway_turn_authority(stack: ExitStack, paths: GatewayPaths, request_id: str) -> Path:
    transition = _turn_transition_path(paths, request_id)
    # 补核期间也走原出生门，避免一个早到的创建者跨过授权，在清退之后重建旧 inode。
    if _retirement_scope(paths) is not None:
        token = _TURN_LOCK.set(_TurnLockScope(paths, str(request_id).strip(), transition, threading.get_ident()))
        # 后入栈的锁先释放；释放中的 sidecar 退役仍需当前回合的权威信息。
        stack.callback(_TURN_LOCK.reset, token)
    return transition


@contextmanager
def gateway_turn_transition(paths: GatewayPaths, request_id: str, *, blocking: bool = True):
    from ..concurrency.lock_order import LockLevel

    with ExitStack() as stack:
        transition = _enter_gateway_turn_authority(stack, paths, request_id)
        try:
            stack.enter_context(locked_file_transition(transition, blocking=blocking, category=LockLevel.T))
        except _RetiredTurnSidecar:
            acquired = stack.enter_context(_terminal_replay_transition(
                _retired_replay_transition_path(transition), str(request_id).strip(), blocking=blocking))
            if not acquired:
                raise BlockingIOError("gateway_terminal_replay_busy") from None
        yield


@contextmanager
def try_gateway_turn_transition(paths: GatewayPaths, request_id: str, *, create: bool = True):
    """续租和维护可只借现存 inode，由调用方复核原租约世代。"""
    from ..concurrency.lock_order import LockLevel

    with ExitStack() as stack:
        transition = _enter_gateway_turn_authority(stack, paths, request_id)
        try:
            acquired = stack.enter_context(try_locked_file_transition(transition, category=LockLevel.T, create=create))
        except _RetiredTurnSidecar:
            acquired = stack.enter_context(_terminal_replay_transition(
                _retired_replay_transition_path(transition), str(request_id).strip(), blocking=False)) if create else False
        yield acquired


# 网关文件锁的身份在取得锁期间变化时允许的重新确认次数。
_LOCK_IDENTITY_RETRY_COUNT = 5


# LLM: 锁与数据文件同口径私有（0600/0700）；缺失目录经 no-follow 原语按 0700 建、已存在一律不动（lkp/pdp）；保留 blocking=False 非阻塞语义。
# 函数用途: 在 <path>.lock 上取排他锁，包裹调用方的临界区。
@contextmanager
def _locked_file_path(path: Path, level=None):
    from ..concurrency.lock_order import category_for_path, lock_wait_start, record_lock_timing

    if level is None:
        level = category_for_path(path, None)
    started = lock_wait_start("file")
    acquired = None
    handle = None
    try:
        handle = _acquire_verified_lock(path)
        acquired = time.monotonic_ns() if started is not None else None
        yield
    finally:
        try:
            if handle is not None:
                try:
                    _unlink_retired_turn_sidecar(path, handle)
                finally:
                    _release_transition_file_handle(handle, True)
        finally:
            record_lock_timing(level, "file", started, acquired)


# LLM: 取锁重试循环独立成函数（压平临界区的嵌套）：每轮"打开→阻塞取锁→核对身份"；身份不符说明锁文件
#   被清理器换掉，关闭后重开重试；取锁本身异常时关闭句柄再冒泡，不泄漏 fd；超上限抛 BlockingIOError。
# 函数用途: 反复取锁直到 fd 与锁路径身份一致，返回已验证的锁句柄。
def _acquire_verified_lock(path: Path):
    lock_path = path.with_name(path.name + ".lock")
    for _ in range(_LOCK_IDENTITY_RETRY_COUNT):
        handle = _open_lock_handle(path)
        try:
            _flock_exclusive(handle)
        except BaseException:
            handle.close()
            raise
        if _lock_handle_matches_path(handle, lock_path):
            return handle
        handle.close()
    raise BlockingIOError("锁文件身份反复变化，放弃取锁")


# LLM: 身份核对只比较 (st_dev, st_ino)，不看 mtime/权限；路径缺失或不可 stat 一律视为不匹配（fail-closed）。
# 函数用途: 核对锁句柄与锁路径当前指向同一个 inode。
def _lock_handle_matches_path(handle, lock_path: Path) -> bool:
    if isinstance(handle, _LockDescriptorHandle) and handle.opened_real_path is not None:
        return lock_descriptor_still_current(handle.fileno(), lock_path, handle.opened_real_path)
    return _descriptor_matches_lock_path(handle.fileno(), lock_path)


# LLM: 锁文件与数据文件同口径私有（文件 0600、父目录 0700、不跟随符号链接）：原来 lock_path.open("a+")+mkdir
#   会按 umask 落成 0644/0755，同机他用户可打开并 flock 卡住宿主写入（ds3 统一锁写法时漏掉的第四处）。
#   经 open_private_lock_beneath_tightened 拿 fd（已存在宽权限锁打开时收紧到 0600），再包为轻量描述符句柄；
#   flock / Windows byte-lock / close 的既有用法不变。
# 函数用途: 打开一个私有锁文件句柄，顺带把已存在的宽权限锁收紧到 0600。
def _open_lock_handle(path: Path):
    lock_path = path.with_name(path.name + ".lock")
    turn = _TURN_LOCK.get()
    if turn is not None and turn.transition == path and turn.owner_thread == threading.get_ident():
        try:
            return _open_existing_lock_handle(lock_path)
        except FileNotFoundError:
            with _turn_birth_gate(path):
                scope = _retirement_scope(turn.paths)
                if scope is None:
                    raise BlockingIOError("gateway_turn_lock_retirement_authority_changed") from None
                try:
                    return _open_existing_lock_handle(lock_path)
                except FileNotFoundError:
                    if scope.sources is not None and _committed_turn(turn.paths, turn.request_id) is not None:
                        raise _RetiredTurnSidecar(str(path)) from None
                    descriptor = open_private_lock_at_path_tightened(lock_path)
    else:
        descriptor = open_private_lock_at_path_tightened(lock_path)
    return _LockDescriptorHandle(descriptor, directory_real_path(descriptor))


def _open_existing_lock_handle(lock_path: Path):
    path = Path(os.path.abspath(lock_path))
    root, parts = Path(path.anchor), path.parts[1:]
    flags = os.O_RDWR | _O_NOFOLLOW | _O_NONBLOCK
    if nofollow_fs._supports_dir_fd():
        directory = open_verified_nofollow_directory(path.parent)
        try:
            before = os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)
            if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise OSError(errno.EINVAL, "gateway lock is not a single-linked regular file")
            descriptor = os.open(parts[-1], flags, dir_fd=directory)
        finally:
            os.close(directory)
    else:
        parent = nofollow_fs._portable_directory(root, parts[:-1], create=False)
        if not stat.S_ISREG((parent / parts[-1]).lstat().st_mode):
            raise OSError(errno.EINVAL, "gateway lock is not a regular file")
        descriptor = os.open(parent / parts[-1], flags)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(errno.EINVAL, "gateway lock is not a single-linked regular file")
        return _LockDescriptorHandle(descriptor, directory_real_path(descriptor))
    except BaseException:
        os.close(descriptor)
        raise


# LLM: 调用方给的是完整锁路径；这里把绝对路径拆成“已存在的最近祖先 + 其余缺失段”（与其余锁调用点共用
#   nofollow_fs.split_existing_anchor），让缺失目录仍统一经 no-follow 原语按 0700 创建。
# 函数用途: 打开一个私有锁文件描述符。
def _open_private_lock_descriptor(lock_path: Path) -> int:
    return open_private_lock_at_path_tightened(lock_path)


# LLM: Gateway 以 POSIX flock 或 Windows 字节锁实现同一阻塞跨进程边界；无可用原语必须拒绝，不能退为仅线程锁而破坏单次执行合同。
# 函数用途: 跨平台独占当前 lock 文件，直到同路径的另一个进程释放事务。
def _flock_exclusive(handle) -> None:
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        return
    if msvcrt is not None:
        _ensure_windows_lock_byte(handle)
        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                return
            except OSError as exc:
                if not _is_file_lock_contention(exc):
                    raise
                time.sleep(0.05)
    raise RuntimeError("cross-process file locking is unavailable on this platform")


# LLM: Gateway 非阻塞锁探测区分活跃占用与遗留回执；仅明确锁竞争返回 False，其它系统错误传播，修改须联查回执恢复。
# 函数用途: 尝试取得 OS 文件锁并返回是否成功，不等待另一个进程释放。
def _try_flock_exclusive(handle) -> bool:
    if fcntl is not None:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN}:
                return False
            raise
        return True
    if msvcrt is not None:
        _ensure_windows_lock_byte(handle)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if _is_file_lock_contention(exc):
                return False
            raise
        return True
    raise RuntimeError("cross-process file locking is unavailable on this platform")


# LLM: Gateway 解锁必须对应取锁平台原语，Windows 固定字节零；调用方在 finally 中执行，不能因业务异常泄漏锁所有权。
# 函数用途: 释放当前 lock 文件的跨进程独占锁。
def _flock_unlock(handle) -> None:
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return
    if msvcrt is not None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


# LLM: Gateway 的 Windows 锁依赖固定字节而非 inode；首次取锁前可写入哨兵字节，不得把锁文件当业务正文，修改须联查 Windows 锁测试。
# 函数用途: 确保 Windows byte-range lock 有固定的第 0 字节可锁。
def _ensure_windows_lock_byte(handle) -> None:
    handle.seek(0, 2)
    if handle.tell() == 0:
        handle.write("\0" if isinstance(handle, TextIOBase) else b"\0")
        handle.flush()
    handle.seek(0)


# LLM: Gateway 仅将明确 errno/winerror 锁竞争码视作占用；坏句柄、磁盘故障及不支持操作不得伪装为 busy。
# 函数用途: 判断一次跨平台文件锁失败是否只是“锁正被其他进程占用”。
def _is_file_lock_contention(exc: OSError) -> bool:
    contention_errnos = {errno.EACCES, errno.EAGAIN}
    deadlock_errno = getattr(errno, "EDEADLK", None)
    if deadlock_errno is not None:
        contention_errnos.add(deadlock_errno)
    if exc.errno in contention_errnos:
        return True
    return getattr(exc, "winerror", None) in {33}


# 孤儿锁 sidecar 的最小年龄：24 小时宽限，避开“文件刚删、别的进程还握着旧句柄读写”的窗口，又让清理每天都能收掉积压；纯维护动作，不加配置开关。
_ORPHAN_LOCK_MIN_AGE_SECONDS = 24 * 3600


# LLM: 请求队列的读写都会给数据文件建 <name>.lock sidecar（_open_lock_handle/_locked_file_path），
#   文件归档/删除后 sidecar 没有任何删除路径，会长期累积（真机 3000+ 空锁文件）。清理只删同时满足三条的：
#   对应数据文件已不存在、mtime 早于宽限（见上）、且能非阻塞拿到 flock（拿不到=有人正持锁）。
#   数据文件还在、宽限内、拿不到锁的一律不动；单文件失败只跳过，绝不把异常抛给维护巡。
# LLM: owner显式过滤逻辑锁并传固定目录FD，扫描/复核/删除不重走可被替换的路径；transition逐锁调用，默认Gateway不变。
# 函数用途: 清扫已登记目录的孤儿伴生锁，可由owner根固定目录句柄后安全回收。
def cleanup_orphan_lock_files(directory: Path, *, now: float | None = None,
                              data_sidecars_only: bool = False, commit_transition=None,
                              directory_fd: int | None = None) -> int:
    if directory_fd is None and not directory.is_dir():
        return 0
    current = time.time() if now is None else now
    try:
        candidates = (sorted(directory.glob("*.lock")) if directory_fd is None else
                      [directory / name for name in sorted(os.listdir(directory_fd)) if name.endswith(".lock")])
    except OSError:
        return 0
    removed = 0
    for lock_path in candidates:
        if data_sidecars_only and not lock_path.with_suffix("").suffix:
            continue
        # 每个候选的原试锁/复核/删除作为单独步骤，授权撤回不能被清扫器吞掉。
        # LLM: 同步transition只执行这一个已枚举锁；绑定路径防延迟闭包取到后续循环项。
        # 函数用途: 沿原试锁与身份核验尝试删除一个孤儿伴生文件。
        def operation(lock_path=lock_path):
            if directory_fd is not None:
                return _cleanup_orphan_lock_at(directory_fd, lock_path.name, current=current)
            return _cleanup_one_orphan_lock(lock_path, current=current)
        removed += bool(operation() if commit_transition is None else commit_transition(operation))
    return removed


# LLM: 0a 增量清扫的单名判定：先看数据文件是否还在（在就不是孤儿，也不记到龄），再看年龄；未到 24 小时宽限的孤儿候选返回
#   到龄的墙钟时刻，供清扫线程到点回访；到龄的才走 _remove_orphan_lock_file（非阻塞拿锁、核 inode、复核数据缺失与年龄）。
#   单文件失败只跳过，绝不把异常抛给清扫循环。
# 函数用途: 判定并尝试删除一个孤儿锁名，返回（是否删除，未到宽限孤儿候选的到龄墙钟时刻）。
def sweep_orphan_lock_name(directory: Path, name: str, *, current: float) -> tuple[bool, float | None]:
    if len(name) <= len(".lock") or not name.endswith(".lock"):
        return False, None
    lock_path = directory / name
    try:
        if os.path.lexists(lock_path.with_name(name[: -len(".lock")])):
            return False, None
        info = lock_path.lstat()
        modified_at = info.st_mtime
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return False, None
    except OSError:  # absent: vanished or unreadable lock candidate is skipped cleanly
        return False, None
    eligible_at = modified_at + _ORPHAN_LOCK_MIN_AGE_SECONDS
    if current < eligible_at:
        return False, eligible_at
    try:
        return _remove_orphan_lock_file(lock_path, current=current), None
    except Exception:  # noqa: BLE001 单个坏锁文件不能中断整轮清扫
        return False, None


# LLM: owner固定目录FD内只开现存单链接普通锁；fdopen接管失败关闭raw FD，try-flock后重核inode/年龄/数据缺失，unlink仍dirfd。
# 函数用途: 安全回收一个owner孤儿伴生锁，祖先路径被换成外部链接也不会改扫外部目录。
def _cleanup_orphan_lock_at(directory_fd: int, name: str, *, current: float,
                            min_age_seconds: float = _ORPHAN_LOCK_MIN_AGE_SECONDS,
                            confirm: Callable[[os.stat_result], bool] | None = None,
                            on_skip: Callable[[str], None] | None = None) -> bool:
    # 只在原非阻塞尝试里提供确证的保留原因；锁已不存在不算跳过。
    skip = "proof_missing"
    try:
        info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or current - info.st_mtime < min_age_seconds
                or _lock_data_exists_at(directory_fd, name)):
            return False
        descriptor = os.open(name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        handle = _LockDescriptorHandle(descriptor)
        with handle:
            if not _try_flock_exclusive(handle):
                skip = "busy"
                return False
            opened = os.fstat(handle.fileno())
            # 有规划前像时还要在原锁内重核目录链与锁代次；随后仍由同一个目录 fd 查名和删除。
            if confirm is not None and not confirm(opened):
                return False
            latest = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            identity = (info.st_dev, info.st_ino)
            if ((opened.st_dev, opened.st_ino) != identity or (latest.st_dev, latest.st_ino) != identity
                    or opened.st_nlink != 1 or not stat.S_ISREG(latest.st_mode)
                    or (confirm is not None and (latest.st_nlink != 1 or current - latest.st_mtime < min_age_seconds))
                    or current - opened.st_mtime < min_age_seconds
                    or _lock_data_exists_at(directory_fd, name)):
                return False
            os.unlink(name, dir_fd=directory_fd)
            skip = None
            return True
    except FileNotFoundError:  # absent: the lock is already gone; nothing to retire and no skip to report
        skip = None
        return False
    except OSError:
        return False
    finally:
        if on_skip is not None and skip is not None:
            on_skip(skip)


# LLM: 仅在同一固定目录下查伴生数据名，软链接也视为有数据而保留锁，不能跟随到外部路径。
# 函数用途: 判断owner锁对应的数据名是否仍存在。
def _lock_data_exists_at(directory_fd: int, name: str) -> bool:
    try:
        os.stat(name[:-len(".lock")], dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


# LLM: 三条判据（孤儿、超宽限、非活锁）逐条早返回，单文件失败只跳过；拆出来同时压平整轮清扫的嵌套。
# 函数用途: 判断并尝试删除单个孤儿锁文件，真的删掉返回 True。
def _cleanup_one_orphan_lock(lock_path: Path, *, current: float) -> bool:
    if len(lock_path.name) <= len(".lock"):
        return False
    try:
        info = lock_path.lstat()
    except OSError:
        return False
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or current - info.st_mtime < _ORPHAN_LOCK_MIN_AGE_SECONDS):
        return False
    if os.path.lexists(lock_path.with_name(lock_path.name[: -len(".lock")])):
        return False
    try:
        return _remove_orphan_lock_file(lock_path, current=current)
    except Exception:  # noqa: BLE001 单个坏锁文件不能中断整轮清扫
        return False


# LLM: 必须在锁文件本体上试锁：_open_lock_handle 是"数据文件路径"入口，会再加一层 .lock，
#   用它探测会永远拿得到 <name>.lock.lock，活锁保护形同虚设（obsfix34b 实测：真实持有者持锁时照样被删）。
#   拿不到锁说明有活进程正在用这把锁，直接放行不动文件。拿到后还必须核对 fd 与当前 lock_path 的 (st_dev, st_ino) 一致、
#   对应数据文件仍不存在且锁 mtime 仍超宽限，防止双清理者与业务写者交错时在旧 inode 上持锁却按路径误删新 inode。
#   Windows 上打开着的文件删不掉：unlink 失败就放弃本次删除（宁可留孤儿，不回退成先 close 再删）。
# 函数用途: 非阻塞试锁并在持锁状态下复核身份与孤儿条件后删掉孤儿锁文件，真的删掉返回 True。
def _remove_orphan_lock_file(lock_path: Path, *, current: float | None = None) -> bool:
    handle = _open_existing_lock_handle(lock_path)
    try:
        if not _try_flock_exclusive(handle) or not _lock_handle_matches_path(handle, lock_path):
            return False
        if os.path.lexists(lock_path.with_name(lock_path.name[: -len(".lock")])):
            return False
        if current is not None and current - os.fstat(handle.fileno()).st_mtime < _ORPHAN_LOCK_MIN_AGE_SECONDS:
            return False
        try:
            lock_path.unlink()
        except OSError:
            return False
        return True
    finally:
        handle.close()


# LLM: 队列文件移出 pending/processing（认领、终态退役、流式归档）后即刻按原孤儿锁协议回收源伴生锁：
#   非阻塞试锁、核 inode、数据仍缺失才删，不等 24h 宽限；持锁者/数据复现一律留给周期清理巡。
#   迟到的阻塞持锁者拿到旧 inode 后身份核对失败会重开新锁，互斥不变；任何异常都不能打断已完成的移动。
# 函数用途: 删除已移走队列文件留下的 <name>.lock sidecar，避免 5Hz 调度目录累积。
def release_moved_lock_sidecar(source: Path) -> bool:
    lock_path = source.with_name(source.name + ".lock")
    try:
        return _remove_orphan_lock_file(lock_path)
    except FileNotFoundError:  # absent: moved request had no lock sidecar to retire
        return False
    except OSError:  # keep: sidecar cleanup is best-effort after atomic move; periodic sweep retries
        return False


# 流式 chunk 文件单次读取上限：整体 f.read() 无上限会 MemoryError，按上限分块读、剩余部分下一拍继续
# （CLI 与 TUI 两个网关客户端共用这一份）。
STREAM_CHUNK_READ_MAX_BYTES = 8 * 1024 * 1024


# LLM: Gateway JSONL 读者可遇写入中的半行；仅 LF 终结的完整行推进字节游标，尾部半个 UTF-8 留待下轮，修改须联查流式读取测试。
# 函数用途: 从字节游标读取一批完整 UTF-8 行，保留尚未写完的最后一行而不误报或丢失。
def read_complete_utf8_rows(
    path: Path,
    offset: int,
    *,
    max_bytes: int,
) -> tuple[tuple[str, ...], int, bool]:
    start = max(0, int(offset or 0))
    limit = max(1, int(max_bytes))
    descriptor = os.open(path, os.O_RDONLY | _O_BINARY)
    try:
        size = int(os.fstat(descriptor).st_size)
        if start > size:
            start = 0
        os.lseek(descriptor, start, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = limit
        while remaining > 0:
            piece = os.read(descriptor, min(65536, remaining))
            if not piece:
                break
            chunks.append(piece)
            remaining -= len(piece)
        data = chunks[0] if len(chunks) == 1 else b"".join(chunks)
    finally:
        os.close(descriptor)
    boundary = data.rfind(b"\n")
    if boundary < 0:
        return (), start, False
    complete = data[: boundary + 1]
    rows: list[str] = []
    decode_error = False
    for raw in complete.split(b"\n")[:-1]:
        try:
            rows.append(raw.decode("utf-8"))
        except UnicodeDecodeError:
            decode_error = True
            rows.append(raw.decode("utf-8", "replace"))
    return tuple(rows), start + len(complete), decode_error


# LLM: Gateway PID 读取仅解析文件整数，缺失或非法返回零；不证明进程存活，也不据此授予停止或回收权。
# 函数用途: 从 PID 文件取得数字，读不到时给状态展示返回零。
def read_pid(path: Path) -> int:

    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


# LLM: Gateway 日志展示读口整文件读取并容错解码，OSError 返回空列表；非正行数返回全文，不可误作有界安全正文读口。
# 函数用途: 提取日志最后若干行，供诊断展示，不改变日志文件。
def tail_lines(path: Path, line_count: int) -> list[str]:

    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    if line_count <= 0:
        return lines
    return lines[-line_count:]


# LLM: 前缀与工具层守卫共用 common.logical_reference_ids 的同一常量（禁止另写一份字面量）；
#   守卫按"前缀 + 冒号 + call 编号"形态拒绝把逻辑引用当写路径。
# 函数用途: 生成一次 Gateway 请求号（gwreq-<时间戳>-<随机 hex>）。
def new_gateway_request_id() -> str:

    return f"{GATEWAY_REQUEST_ID_PREFIX}{int(time.time())}-{uuid.uuid4().hex}"


# LLM: Gateway 响应路径由已核验 request_id 与当前 paths 拼接，此处不验证身份、不建目录；调用方必须先守住请求归属和 ID 合同。
# 函数用途: 取得某个请求在 responses 目录中的 JSON 文件路径。
def gateway_response_path(paths: GatewayPaths, request_id: str) -> Path:

    return paths.responses / f"{request_id}.json"


# LLM: 这些目录的 JSON 读/写都走 _locked_file_path（<name>.lock sidecar），文件归档/删除后 sidecar 会累积；
#   锁清理巡只扫这一份清单（队列四个目录、终态副本、响应、input_receipts、client_outbox、control_operations），
#   turn_transitions 的租约要以原终态及旧代排空事实清退，不能靠摘要文件名推断为孤儿。
#   各目录仅非递归扫描，不包含 input_receipts/by_turn/*；
#   新增别的锁目录要同步加进来。清理只删孤儿（见 cleanup_orphan_lock_files），活锁与在用文件不动。
# 函数用途: 列出会积累锁 sidecar 的 Gateway 目录，供周期清理。
def gateway_lock_sidecar_dirs(paths: GatewayPaths) -> tuple[Path, ...]:
    kept = _kept_files()
    candidates = (
        paths.inbox,
        paths.processing,
        paths.done,
        paths.failed,
        paths.terminal,
        paths.responses,
        paths.root / "input_receipts",
        paths.root / "client_outbox",
        paths.root / "control_operations",
    )
    return tuple(folder for folder in candidates if kept.active_dir(folder) is None)


# LLM: 队列计数只投影目录事实，不读取请求或参与准入；scandir 复用目录类型，避免逐文件 stat 抢占状态线程。
# 函数用途: 轻量统计等待和执行数量，历史归档仅在调用方明确需要时纳入。
def gateway_request_counts(
    paths: GatewayPaths, *, include_archives: bool = False, require_readable: bool = False,
    count_directory: Callable[[Path], int] | None = None,
) -> dict[str, int]:
    kept = _kept_files()

    # LLM: 保持只计 JSON 普通文件的原语义；有界迭代，不把队列正文或所有 Path 常驻内存。
    # 函数用途: 一次目录遍历计数，避免高并发时重复释放和争抢 GIL。
    def count_json(path: Path) -> int:
        try:
            if count_directory is not None:
                return count_directory(path)
            if kept.active_dir(path) is not None:
                return kept.count_dir(path, "*.json")
            with os.scandir(path) as entries:
                return sum(1 for item in entries if item.name.endswith(".json") and item.is_file())
        except OSError:
            # 状态发布需区分不可读与确证为空，原本地诊断仍可做尽力统计。
            if require_readable:
                raise
            return 0

    counts = {
        "pending": count_json(paths.inbox),
        "processing": count_json(paths.processing),
    }
    if include_archives:
        counts.update(
            {
                "done": count_json(paths.done),
                "failed": count_json(paths.failed),
                "responses": count_json(paths.responses),
            }
        )
    return counts


@dataclass(frozen=True, slots=True)
class GatewayQueueStats:
    sampled_at: float | None
    pending: int = 0
    processing: int = 0
    oldest_pending_mtime: float | None = None
    oldest_processing_mtime: float | None = None

    def counts(self) -> dict[str, int]:
        return {"pending": self.pending, "processing": self.processing}

    def ages(self, *, now: float | None = None) -> dict[str, float]:
        reference = self.sampled_at if now is None else now

        def age(mtime: float | None) -> float:
            return round(reference - mtime, 3) if reference is not None and mtime is not None else 0.0

        return {
            "oldest_pending_age_seconds": age(self.oldest_pending_mtime),
            "oldest_processing_age_seconds": age(self.oldest_processing_mtime),
        }


class _QueueDirectory:
    """The normal live projection is keyed by basename, with no per-event tombstones."""

    def __init__(self):
        self.files = KeyedHeap()
        self.count = 0
        self.oldest = None
        self.overflow = False

    def observe(self, name, info):
        mtime = info.st_mtime if info is not None and stat.S_ISREG(info.st_mode) else None
        if mtime is None:
            self.files.discard(name)
        elif len(self.files) < 65536 or name in self.files:
            self.files.put(name, mtime)
        else:
            # Beyond the resident projection limit use streaming snapshots, never truncate totals.
            self.overflow = True
            self.count += 1
            self.oldest = mtime if self.oldest is None else min(self.oldest, mtime)

    def summary(self):
        oldest = self.oldest
        if self.files:
            oldest = self.files.first()[0] if oldest is None else min(oldest, self.files.first()[0])
        return len(self.files) + self.count, oldest


class GatewayQueueCensus:
    """Single heartbeat reader. Incomplete repairs never replace the last published pair."""

    def __init__(self, paths, *, page=STORAGE_LANE_SLICE_ENTRIES):
        self.paths = paths
        self.directories = (paths.inbox, paths.processing)
        self.page = page
        self.rows = self.scan = self.stamp = self.scan_stamp = None
        self.hints = OrderedDict()
        self.audit_at = 0.0
        self._held_fds: list[int | None] = [None, None]
        self._held_reals: list[bytes | None] = [None, None]

    def note(self, request_id):
        if (not isinstance(request_id, str) or not request_id or "/" in request_id
                or "\\" in request_id or "\0" in request_id or ":" in request_id):
            self.audit_at = 0.0
        elif len(self.hints) < 4096:
            self.hints[request_id + ".json"] = None
        else:
            self.audit_at = 0.0

    def _close_held_dirs(self):
        for idx, descriptor in enumerate(self._held_fds):
            if descriptor is not None:
                self._held_fds[idx] = None
                self._held_reals[idx] = None
                try:
                    os.close(descriptor)
                except OSError as exc:
                    if exc.errno != errno.EBADF:
                        raise

    def close(self):
        if self.scan is not None:
            self.scan.close()
            self.scan = None
        self._close_held_dirs()

    def _directory_stat_info(self, index: int, directory: Path) -> os.stat_result:
        if sys.platform == "linux" and nofollow_fs._can_hold_directories():
            descriptor = self._held_fds[index]
            expected_real = self._held_reals[index]
            if descriptor is not None and expected_real is not None:
                info = os.fstat(descriptor)
                if info.st_nlink > 0 and directory_real_path(descriptor) == expected_real:
                    return info
                self._held_fds[index] = None
                self._held_reals[index] = None
                os.close(descriptor)
            try:
                opened = os.open(directory, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
            except OSError:  # absent: missing or non-regular directory falls back to directory.stat() error reporting
                opened = -1
            if opened >= 0:
                real = directory_real_path(opened)
                info = os.fstat(opened)
                if real is not None and stat.S_ISDIR(info.st_mode) and info.st_nlink > 0:
                    self._held_fds[index] = opened
                    self._held_reals[index] = real
                    return info
                os.close(opened)
        return directory.stat()

    def _entries(self):
        rows = (_QueueDirectory(), _QueueDirectory())
        for directory, row in zip(self.directories, rows, strict=True):
            with os.scandir(directory) as entries:
                for item in entries:
                    if item.name.endswith(".json"):
                        try:
                            row.observe(item.name, item.stat())
                        except FileNotFoundError:
                            pass
                    yield
        return rows

    def _stamp(self):
        return tuple(
            (s.st_dev, s.st_ino, s.st_mtime_ns, s.st_ctime_ns)
            for s in (self._directory_stat_info(idx, directory) for idx, directory in enumerate(self.directories))
        )

    @staticmethod
    def _refresh(directory, row, name):
        try:
            info = (directory / name).stat()
        except FileNotFoundError:
            info = None
        row.observe(name, info)

    def _snapshot(self):
        # A worker may touch the oldest file in place without changing the directory.
        # Verify the two current heads; the paced audit also covers a backdated non-head.
        for directory, row in zip(self.directories, self.rows, strict=True):
            if row.files and not row.overflow:
                self._refresh(directory, row, row.files.first()[1])
        pending, processing = self.rows
        left, oldest_left = pending.summary()
        right, oldest_right = processing.summary()
        return GatewayQueueStats(time.time(), left, right, oldest_left, oldest_right)

    def _apply(self, stamp, deadline, before_entry):
        for _ in range(min(len(self.hints), self.page)):
            if (before_entry and not before_entry()) or time.monotonic() >= deadline:
                return None
            name = next(iter(self.hints))
            for directory, row in zip(self.directories, self.rows, strict=True):
                self._refresh(directory, row, name)
            del self.hints[name]
            if any(row.overflow for row in self.rows):
                self.audit_at = 0.0
                return None
        if self.hints:
            return None
        self.stamp = stamp
        return self._snapshot()

    def sample(self, *, before_entry=None):
        kept = _kept_files()
        if kept.is_enabled(self.paths.root, scope="gateway"):
            stamp = (kept.change_token(self.paths.inbox), kept.change_token(self.paths.processing))
            if self.rows is not None and stamp == self.stamp:
                pending_count, pending_oldest, processing_count, processing_oldest = self.rows
                return GatewayQueueStats(time.time(), pending_count, processing_count, pending_oldest, processing_oldest)
            pending_count, pending_oldest_ns = kept.dir_stats(self.paths.inbox, "*.json")
            processing_count, processing_oldest_ns = kept.dir_stats(self.paths.processing, "*.json")
            pending_oldest = None if pending_oldest_ns is None else pending_oldest_ns / 1_000_000_000
            processing_oldest = None if processing_oldest_ns is None else processing_oldest_ns / 1_000_000_000
            self.rows = (pending_count, pending_oldest, processing_count, processing_oldest)
            self.stamp = stamp
            return GatewayQueueStats(time.time(), pending_count, processing_count, pending_oldest, processing_oldest)
        from .request_event_hub import hub_for_paths

        hub = hub_for_paths(self.paths)
        if hub is not None:
            changes, gap = hub.take_queue_changes()
            for request_id in changes:
                self.note(request_id)
            if gap:
                self.audit_at = 0.0
        stamp = self._stamp()
        now = time.monotonic()
        deadline = now + STORAGE_LANE_SLICE_MS / 1000.0
        changed = stamp != self.stamp
        can_patch = self.rows is not None and not any(row.overflow for row in self.rows)
        if self.hints and can_patch and self.scan is None and now < self.audit_at:
            # Never infer a lifecycle transition from a notice. One ID may already have
            # been written, claimed, and released by the time the reader gets to it.
            if all(a[:2] == b[:2] for a, b in zip(stamp, self.stamp, strict=True)):
                return self._apply(stamp, deadline, before_entry)
        if self.scan is None:
            if self.rows is not None and not changed and now < self.audit_at and not self.hints:
                return self._snapshot()
            self.scan_stamp = stamp
            self.scan = self._entries()
            self.hints.clear()
            self.audit_at = now + 300.0
        try:
            for _ in range(self.page):
                if (before_entry and not before_entry()) or time.monotonic() >= deadline:
                    return None
                next(self.scan)
        except StopIteration as end:
            self.scan = None
            final = self._stamp()
            replaced = any(a[:2] != b[:2] for a, b in zip(final, self.scan_stamp, strict=True))
            if (replaced or not self.audit_at or (final != self.scan_stamp and not self.hints)
                    or (self.hints and any(row.overflow for row in end.value))):
                self.audit_at = 0.0
                return None
            self.rows = end.value
            self.stamp = final
            if self.hints:
                # Reconcile intervening commits before publishing; repeated known mutations
                # need not restart the same cold scan at entry zero forever.
                return self._apply(final, deadline, before_entry)
            return self._snapshot()
        except BaseException:
            self.close()
            self.audit_at = 0.0
            raise
        return None


def gateway_queue_stats(
    paths: GatewayPaths,
    *,
    before_entry: Callable[[], bool] | None = None,
    require_readable: bool = False,
    census: GatewayQueueCensus | None = None,
) -> GatewayQueueStats | None:
    """一次遍历同时取数量与最老 mtime，只用于观测。中断时丢弃未完成样本。"""
    if census is not None:
        return census.sample(before_entry=before_entry)
    sampled_at = time.time()
    kept = _kept_files()
    if kept.is_enabled(paths.root, scope="gateway"):
        pending_count, pending_oldest_ns = kept.dir_stats(paths.inbox, "*.json")
        processing_count, processing_oldest_ns = kept.dir_stats(paths.processing, "*.json")
        return GatewayQueueStats(
            sampled_at,
            pending_count,
            processing_count,
            None if pending_oldest_ns is None else pending_oldest_ns / 1_000_000_000,
            None if processing_oldest_ns is None else processing_oldest_ns / 1_000_000_000,
        )

    def scan(path: Path) -> tuple[int, float | None] | None:
        count = 0
        oldest = None
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    if before_entry is not None and not before_entry():
                        return None
                    if not entry.name.endswith(".json"):
                        continue
                    try:
                        info = entry.stat()
                    except FileNotFoundError:  # absent: entry removed concurrently during directory scan
                        continue
                    if stat.S_ISREG(info.st_mode):
                        count += 1
                        oldest = info.st_mtime if oldest is None else min(oldest, info.st_mtime)
        except OSError:
            if require_readable:
                raise
            return 0, None
        return count, oldest

    pending = scan(paths.inbox)
    if pending is None:
        return None
    processing = scan(paths.processing)
    if processing is None:
        return None
    return GatewayQueueStats(sampled_at, pending[0], processing[0], pending[1], processing[1])


def gateway_queue_ages(paths: GatewayPaths) -> dict[str, float]:
    """保留原独立年龄读口及其尽力读取行为。"""
    stats = gateway_queue_stats(paths)
    assert stats is not None
    return stats.ages()


# LLM: 请求队列文件也是宿主数据；tmp 与目标都按私有权限落盘（目录 0700、文件出生 0600、
#   已有宽权限文件下次入队即收紧）。读取方（TUI、适配器、派活工具、后台服务）都是同一个系统用户。
# 函数用途: 把一个 Gateway 请求写进 inbox 队列并返回目标路径（仅本人可读写）。
def write_gateway_request(paths: GatewayPaths, payload: dict) -> Path:
    from .inbox_fairness import reserve_gateway_inbox

    request_id = str(payload["id"])
    target = paths.inbox / f"{request_id}.json"
    kept = _kept_files()
    tx_scope = kept.transaction(paths.root, scope="gateway", durable=True) if kept.is_enabled(paths.root, scope="gateway") else nullcontext()
    with tx_scope:
        with reserve_gateway_inbox(paths, payload, source="request"):
            write_json_file_atomic(target, payload, sort_keys=True, durability="admission")
    from ..observability.concurrency_metrics import gateway_request_enqueued

    gateway_request_enqueued()  # §6-A 进队计数(与 claimed 对比:排队饿死 vs 认领后卡首轮一眼可分)
    return target


# LLM: 原T锁内允许可信来源最后复核后同步提交；cell只在本PID/thread有效一次，callback存在不授C/P1许可，退出即失效。
#   stable id重放沿原receipt/完整摘要，不复活归档任务；修改时联测输入重放及C后台来源生命周期。
# 函数用途: 按稳定请求ID只入队一次，可由原C生产者在同一输入事务内作最终核权。
def write_gateway_request_once(paths: GatewayPaths, payload: dict, *, commit_transition: Callable | None = None) -> tuple[Path, bool]:
    if commit_transition is not None and not callable(commit_transition):
        raise TypeError("gateway_request_commit_transition_required")
    request_id = str(payload.get("id") or "").strip()
    if not request_id:
        raise ValueError("gateway request id is required")
    expected_digest = _gateway_client_input_digest(payload)
    if not expected_digest:
        raise ValueError("gateway idempotent request requires client_input_digest")
    metadata = payload.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    from .input_delivery_service import (
        gateway_input_transition,
        load_or_prepare_gateway_input_locked,
        queue_gateway_input_locked,
    )

    window = [False, os.getpid(), threading.get_ident(), False]

    # LLM: 原cell只在本次T内启用；PID/thread不符、重复或退出后先拒绝，实际C/ports来源仍由外层真实原末门复核。
    # 函数用途: 在同一输入事务内提交一次prepare与queue，不允许保存裸写叶在稍后继续落盘。
    def commit():
        if not window[0] or window[1:3] != [os.getpid(), threading.get_ident()] or window[3]:
            raise ValueError("gateway_request_commit_window_required")
        window[3] = True
        receipt, _prepared = load_or_prepare_gateway_input_locked(
            paths,
            request_id=request_id,
            client_input_digest=expected_digest,
            client_message_id=str(metadata.get("message_id") or "").strip(),
            guidance_dedupe_key="",
            prepared_request=payload,
        )
        return queue_gateway_input_locked(paths, receipt)

    kept = _kept_files()
    with gateway_input_transition(paths, request_id):
        tx_scope = kept.transaction(paths.root, scope="gateway", durable=True) if kept.is_enabled(paths.root, scope="gateway") else nullcontext()
        with tx_scope:
            window[0] = True
            try:
                receipt, created = commit() if commit_transition is None else commit_transition(commit)
            finally:
                window[0] = False
    if created:
        from .request_event_hub import notify_committed
        notify_committed(paths, request_id, "written", payload=payload)
    kept = _kept_files()
    for folder in (paths.inbox, paths.processing, paths.done, paths.failed):
        candidate = folder / f"{request_id}.json"
        present = kept.exists(candidate) if kept.active_ref(candidate) is not None else candidate.is_file()
        if present:
            return candidate, created
    return gateway_response_path(paths, receipt.request_id), created


# LLM: Gateway 客户端输入摘要来自 HTTP/客户端结构化 metadata；缺值保持空，旧随机请求不能借缺值与幂等输入判等。
# 函数用途: 读取一次幂等 Gateway 请求的稳定输入指纹。
def _gateway_client_input_digest(payload: dict) -> str:
    metadata = payload.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    return str(metadata.get("client_input_digest") or "").strip()


# LLM: Gateway 历史兼容写口委托唯一去重实现，可能追加或原子修复磁盘历史；不返回是否写入，修改须联查 once 入口。
# 函数用途: 将请求历史同步到可重建的历史投影，按请求号去重。
def append_gateway_history(paths: GatewayPaths, payload: dict) -> None:
    append_gateway_history_once(paths, payload)


# LLM: 历史投影按请求唯一键更新，共用原历史转换锁；旧JSONL只做定批迁移，终态文件仍是完成权威。
# 函数用途: 点更新一条历史摘要，完全相同的重放不写，不读取或复制整份历史。
def append_gateway_history_once(paths: GatewayPaths, payload: dict) -> bool:
    from .gateway_history_index import GatewayHistoryIndex

    return GatewayHistoryIndex(paths).append(payload)
