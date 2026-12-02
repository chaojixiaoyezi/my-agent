# LLM: 审计唯一文件账保原脱敏/字节/顺序，新增非阻塞只透传原锁，文件失败不得宣称已记录；LocalStore旁路语义保持。
# 模块用途: 保存原审计事件，C可拒绝显式锁等待，不新建业务事务账。


from __future__ import annotations

import json
import math
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..common.json_io import append_private_jsonl_records, path_thread_lock
from ..common.nofollow_fs import ensure_private_dir
from ..runtime_errors import runtime_error_report
from ..user_space.storage_lanes import STORAGE_LANE_SLICE_BYTES, STORAGE_LANE_SLICE_ENTRIES
from .paths import (
    audit_first_line_quarantine_dir,
    audit_rotation_journal,
    audit_uses_daily_segments,
    resolve_audit_paths,
)
from .records import (
    AuditAction,
    AuditEntry,
    AuditStatus,
    LogParams,
    enum_value,
)

if TYPE_CHECKING:
    from ..local_storage import LocalStore
    from ..settings.config import AgentConfig


def _audit_enabled(config: AgentConfig) -> bool:
    raw_value = getattr(config, "audit_enabled", True)
    if isinstance(raw_value, str):
        normalized = raw_value.strip().lower()
        if normalized in {"false", "0"}:
            return False
        if normalized in {"true", "1"}:
            return True
        return True
    return bool(raw_value)


# 审计 details 里键名命中这些词的值一律脱敏(防 secret/口令/凭据落审计文件造成二次泄漏,审计 #13)。
# 学 参考实现 AuditLedger 禁用键 + 通道运行时 redactSensitiveText 默认开。command/output/path 属审计价值,不脱敏。
_FORBIDDEN_AUDIT_KEY_PARTS = (
    "secret", "token", "password", "passwd", "api_key", "apikey", "access_key", "secret_key",
    "private_key", "credential", "authorization", "ciphertext", "session_key",
)


def _is_forbidden_audit_key(key: object) -> bool:
    low = str(key).lower()
    return any(part in low for part in _FORBIDDEN_AUDIT_KEY_PARTS)


def _redact_audit_value(key: object, value: object) -> object:
    if _is_forbidden_audit_key(key):
        return "[REDACTED]"
    if isinstance(value, dict):
        return _redact_audit_details(value)  # 嵌套 dict 递归脱敏
    return value


def _redact_audit_details(details: dict) -> dict:
    """脱敏审计 details:键名命中敏感词的值替换为 [REDACTED](嵌套 dict 递归)。"""
    return {key: _redact_audit_value(key, value) for key, value in (details or {}).items()}


# 函数用途: 安全审计 timestamp 为有限数值时返回其 UTC 日期；无效首尾不能被猜成今天。
def _audit_line_day(raw):
    """安全审计 timestamp 为有限数值；无效首尾不能被猜成今天。"""
    try:
        row = json.loads(raw)
        stamp = row.get("timestamp") if isinstance(row, dict) else None
        if type(stamp) not in (int, float) or not math.isfinite(stamp):
            return None
        return datetime.fromtimestamp(stamp, tz=timezone.utc).date().isoformat()
    except (ValueError, OverflowError, OSError, RecursionError):
        return None


# LLM: 首行完整且日期有效即为首日（原规则）；首行完整但不可解析时取窗口内第一条有效记录的日期，并带回首行原字节
#   供轮转前隔离；窗口内没有完整首行或没有有效记录时首日未知（不轮转、不隔离）。
# 函数用途: 从活动文件头部窗口返回 (首日, 不可解析首行原字节或 None)。
def _audit_head_first_day(head):
    lines = head.split(b"\n")[:-1]
    if not lines:
        return None, None
    day = _audit_line_day(lines[0])
    if day is not None:
        return day, None
    fallback = next((found for found in map(_audit_line_day, lines[1:]) if found is not None), None)
    return (fallback, lines[0]) if fallback is not None else (None, None)


# 函数用途: 把整段字节写完：短写继续写剩余部分，零进度视为失败（回执不能只落一半）。
def _write_all(descriptor, data):
    view = memoryview(data)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("short write without progress")
        view = view[written:]


# 函数用途: 判断已存在的首行隔离回执是否完整（可解析为对象且记录的摘要与本次首行一致）。
def _quarantine_receipt_complete(folder_fd, name, digest):
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=folder_fd)
    except FileNotFoundError:
        return False
    try:
        data = os.read(descriptor, 1 << 20)
    finally:
        os.close(descriptor)
    try:
        payload = json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        return False
    return isinstance(payload, dict) and payload.get("sha256") == digest


# LLM: 原文件先于可选LocalStore；文件失败上抛、旁路失败尽力诊断，不把审计条目当业务许可或完成事实。
# 类用途: 以原格式记录审计，按显式参数选择是否等待同一文件锁。
class AuditLogger:

    def __init__(
        self,
        config: AgentConfig,
        local_store: LocalStore | None = None,
        *,
        root: Path | str | None = None,
    ):
        self.config = config
        self._local_store = local_store
        paths = resolve_audit_paths(config, root=root)
        self._audit_root = paths.root
        self._audit_file = paths.log_file
        self._trusted_root = (
            Path(os.path.abspath(os.path.expanduser(os.fspath(root))))
            if root is not None
            else None
        )
        self._first_audit_day = None
        if self.enabled:
            if self._trusted_root is not None:
                ensure_private_dir(self._audit_root, canonical_root=self._trusted_root)
            else:
                ensure_private_dir(self._audit_root)

    # LLM: 审计开关每次读取当前配置，不维护构造期副本，不提供独立写入口。
    # 函数用途: 返回审计记录此刻是否启用。
    @property
    def enabled(self) -> bool:
        return _audit_enabled(self.config)

    def _generate_entry_id(self) -> str:
        """生成条目 ID:秒级戳(可读/可排序)+ UUID4(122 位,无碰撞)。

        原 2 字节随机(16 位)+ 秒级戳在同秒高频审计下生日碰撞概率高(~256 条/秒即约 50%),
        导致审计条目 ID 重复、溯源串号(审计 #16)。改 UUID4 彻底消除碰撞。
        """
        import uuid

        return f"audit_{int(time.time())}_{uuid.uuid4().hex}"

    # LLM: 默认保原file→localstore写序；C仅给文件锁传False，失败仍原样抛，不把点击审计当业务完成。
    # 函数用途: 记录同一原审计条目，可选拒绝文件锁等待。
    def log(
        self,
        params: LogParams,
        *, blocking: bool = True,
    ) -> AuditEntry:
        if not isinstance(params, LogParams):
            raise TypeError("AuditLogger.log() requires LogParams")
        entry = self._entry_from_params(params)
        if not self.enabled:
            return entry
        if blocking:
            self._write_to_file(entry)
        else:
            self._write_to_file(entry,blocking=False)
        if self._local_store is not None:
            self._write_to_local_store(entry)
        return entry

    def _entry_from_params(self, log_params: LogParams) -> AuditEntry:
        return AuditEntry(
            entry_id=self._generate_entry_id(),
            timestamp=time.time(),
            action=enum_value(log_params.action),
            user_id=log_params.user_id,
            channel=log_params.channel,
            target_type=log_params.target_type,
            target_id=log_params.target_id,
            status=enum_value(log_params.status),
            details=_redact_audit_details(log_params.details or {}),  # 脱敏:密钥/口令不落审计文件(审计 #13)
            ip_address=log_params.ip_address,
            user_agent=log_params.user_agent,
        )

    # LLM: 审计账唯一落盘口：append_private_jsonl_records 在同一把线程锁 + fcntl 锁内追加，文件 0600、
    #   目录缺失才按 0700 新建（pdp 2026-10-03）；格式与旧裸写逐字节一致（ensure_ascii=False、不排序键、一行一条）。
    # 函数用途: 把一条审计条目以仅本人可读写权限追加进审计账文件。
    # LLM: 字节/脱敏/路径不变，只透传原append锁参数；锁忙不能假称已留审计。
    # 函数用途: 以原格式私有追加审计事实。
    def _write_to_file(self, entry: AuditEntry, *, blocking: bool = True) -> None:
        if self._trusted_root is not None:
            from .query import (
                UnsafeAuditPathError,
                _audit_append_lock,
                _audit_lock_key_path,
                _audit_parent_current,
                _audit_regular,
            )

            ensure_private_dir(self._audit_root, canonical_root=self._trusted_root)
            handle = path_thread_lock(_audit_lock_key_path(self._audit_file, self._trusted_root))
            if not handle.lock.acquire(blocking=blocking):
                raise BlockingIOError("共享文件线程锁繁忙")
            try:
                with _audit_append_lock(
                    None,
                    self._audit_file.name,
                    path=self._audit_file,
                    trusted_root=self._trusted_root,
                    blocking=blocking,
                ) as (parent, root):
                    _audit_parent_current(self._audit_file, root, parent)
                    self._rotate_audit_if_due_unlocked(parent, self._audit_file.name)
                    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
                    try:
                        fd = os.open(self._audit_file.name, flags, 0o600, dir_fd=parent)
                    except OSError as exc:
                        import errno

                        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                            raise UnsafeAuditPathError("unsafe audit path") from exc
                        raise
                    try:
                        _audit_regular(os.fstat(fd))
                        os.fchmod(fd, 0o600)
                        blob = (json.dumps(entry.to_dict(), ensure_ascii=False, sort_keys=False) + "\n").encode("utf-8")
                        _write_all(fd, blob)
                    finally:
                        os.close(fd)
            finally:
                handle.lock.release()
            return
        append_private_jsonl_records(self._audit_file, [entry.to_dict()], sort_keys=False, blocking=blocking)

    # LLM: 持原写入双锁后只读首尾有界窗口，以 rename 封存旧活动文件；轮转条件与原合同一致：达到字节边界、首条记录日期
    #   早于今天、尾行完整且日期有效（首日按文件身份缓存）。首行不可解析时不再永久挡住：取窗口内第一条有效记录的日期，
    #   且尾行有效、不在未来时，按文件身份留一次隔离回执再照常轮转。改名前在同锁内先写轮转回执（卷名 + 原 dev/ino +
    #   字节数）并 fsync，存储迁移的 audit 域据此先续封被改名的前任，高水位之上的行不会离开迁移视野。审计文件在子目录时
    #   持有的是根锚定锁，不带根的旧写者走同名 .lock：改名期间以非阻塞方式也持有它（忙则下次再轮转，绝不在写路径上等待）；
    #   根目录下的审计文件持有的就是这把 .lock，不再重复加锁。
    def _rotate_audit_if_due_unlocked(self, parent_fd, name):
        """持原写入双锁后只读首尾有界窗口，以 rename 封存旧活动文件。"""
        if not audit_uses_daily_segments(self._audit_file, self._trusted_root):
            return
        from .query import _audit_regular

        try:
            info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        _audit_regular(info)
        if info.st_size < STORAGE_LANE_SLICE_BYTES:
            return
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=parent_fd)
        try:
            opened = os.fstat(descriptor)
            _audit_regular(opened)
            identity = (opened.st_dev, opened.st_ino)
            if identity != (info.st_dev, info.st_ino):
                return
            if self._first_audit_day is None or self._first_audit_day[0] != identity:
                head = os.pread(descriptor, 65536, 0)
                self._first_audit_day = (identity, *_audit_head_first_day(head))
            _identity, first_day, unparseable_first = self._first_audit_day
            today = datetime.fromtimestamp(time.time(), tz=timezone.utc).date().isoformat()
            if first_day is None or first_day >= today:
                return
            start = max(0, opened.st_size - 65536)
            tail = os.pread(descriptor, opened.st_size - start, start)
            # 未完成尾行不能提供封存日期；窗口从行中间开始时也不能解析截断行。
            if not tail.endswith(b"\n"):
                return
            lines = tail[:-1].rsplit(b"\n", 1)
            if start and len(lines) == 1:
                return
            last_day = _audit_line_day(lines[-1])
            if last_day is None or (unparseable_first is not None and last_day > today):
                return
            if unparseable_first is not None and not self._quarantine_first_line(parent_fd, unparseable_first, opened):
                return
            segment = self._free_segment_name(parent_fd, last_day)
            if segment is None:
                return
            from contextlib import ExitStack

            from ..common.json_io import _locked_file_path

            with ExitStack() as legacy_writers:
                if Path(os.path.abspath(self._audit_file)).parent != Path(os.path.abspath(self._trusted_root)):
                    try:
                        legacy_writers.enter_context(_locked_file_path(self._audit_file, blocking=False))
                    except BlockingIOError:
                        return
                current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (
                    opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns,
                ):
                    return
                if not self._append_rotation_receipt(parent_fd, segment, current):
                    return
                os.rename(name, segment, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                os.fsync(parent_fd)
                self._first_audit_day = None
        finally:
            os.close(descriptor)

    # 函数用途: 返回该日期下第一个未占用的封存卷名（沿用 audit-<日期>[.<序号>].jsonl），全占用返回 None。
    def _free_segment_name(self, parent_fd, day):
        for sequence in range(STORAGE_LANE_SLICE_ENTRIES):
            suffix = f".{sequence}" if sequence else ""
            segment = f"{self._audit_file.stem}-{day}{suffix}{self._audit_file.suffix}"
            try:
                os.stat(segment, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                return segment
        return None

    # LLM: 回执按文件身份命名、排他创建，跨进程只记一次；已存在的回执须完整（可解析且摘要相符）才算已隔离，残缺的删掉、
    #   本次不轮转、下次重写。写入短写续写到完整再 fsync；写不完整时删掉残缺文件并返回 False，调用方不改名。
    # 函数用途: 为不可解析的活动文件首行写一次性隔离回执，返回回执是否完整落盘。
    def _quarantine_first_line(self, parent_fd, raw, info):
        import base64
        import hashlib

        folder = audit_first_line_quarantine_dir(self._audit_file).name
        digest = hashlib.sha256(raw).hexdigest()
        try:
            try:
                os.mkdir(folder, 0o700, dir_fd=parent_fd)
            except FileExistsError:
                pass
            folder_fd = os.open(folder, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_DIRECTORY", 0), dir_fd=parent_fd)
        except OSError:
            return False
        receipt = f"first-line-{info.st_dev}-{info.st_ino}.json"
        try:
            try:
                fd = os.open(receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder_fd)
            except FileExistsError:
                if _quarantine_receipt_complete(folder_fd, receipt, digest):
                    return True
                os.unlink(receipt, dir_fd=folder_fd)
                return False
            payload = {"schema": "audit_first_line_quarantine.v1", "source": self._audit_file.name,
                       "dev": info.st_dev, "ino": info.st_ino, "offset": 0, "bytes": len(raw),
                       "sha256": digest, "raw_b64": base64.b64encode(raw).decode("ascii"),
                       "recorded_at": time.time()}
            try:
                try:
                    _write_all(fd, (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8"))
                    os.fsync(fd)
                finally:
                    os.close(fd)
                os.fsync(folder_fd)
            except OSError:
                os.unlink(receipt, dir_fd=folder_fd)
                return False
            return True
        except OSError:
            return False
        finally:
            os.close(folder_fd)

    # LLM: 回执先于改名落盘（整行写完 + fsync）；写不完整（短写后失败、fsync 失败）时截回原长度并返回 False，调用方不改名、
    #   卷保持活动，下次写入再轮转。崩溃在改名前只留一条未兑现回执，迁移端按卷是否存在且身份相符判断。
    # 函数用途: 在审计目录的轮转回执账末尾追加一条（卷名、原文件 dev/ino、字节数），返回回执是否完整落盘。
    def _append_rotation_receipt(self, parent_fd, segment, info):
        record = {"schema": "audit_rotation.v1", "volume": segment, "dev": info.st_dev, "ino": info.st_ino,
                  "bytes": info.st_size, "rotated_at": time.time()}
        journal = audit_rotation_journal(self._audit_file).name
        try:
            fd = os.open(journal, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600, dir_fd=parent_fd)
        except OSError:
            return False
        try:
            size = os.fstat(fd).st_size
            # 上次追加中断留下的残行先以换行收尾，新回执独占一行（残行按无效回执跳过）。
            lead = "\n" if size and os.pread(fd, 1, size - 1) != b"\n" else ""
            try:
                _write_all(fd, (lead + json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))
                os.fsync(fd)
            except OSError:
                try:
                    os.ftruncate(fd, size)
                except OSError:
                    pass
                return False
            return True
        except OSError:
            return False
        finally:
            os.close(fd)

    def _write_to_local_store(self, entry: AuditEntry) -> None:
        try:
            from ..local_storage import LocalStore

            if isinstance(self._local_store, LocalStore):
                self._local_store.record_event(
                    source="audit",
                    event_type=entry.action,
                    payload={
                        "entry_id": entry.entry_id,
                        "user_id": entry.user_id,
                        "channel": entry.channel,
                        "target_type": entry.target_type,
                        "target_id": entry.target_id,
                        "status": entry.status,
                        "details": entry.details,
                    },
                )
        except Exception as exc:
            self._write_audit_side_effect_error(entry, exc)

    # LLM: 审计写本地库失败不能反过来打断主流程：旁路错误同样按私有追加落进审计根，OSError 直接放弃。
    # 函数用途: 把审计旁路失败的运行时报告写进 audit_side_effect_errors.jsonl。
    def _write_audit_side_effect_error(self, entry: AuditEntry, exc: BaseException) -> None:
        report = runtime_error_report(exc, context="audit.local_store.record_event")
        report["entry_id"] = entry.entry_id
        report["action"] = entry.action
        side_effect_path = self._audit_root / "audit_side_effect_errors.jsonl"
        try:
            # 旁路错误同样写宿主审计目录：私有追加（0600/0700），内容与原 json.dumps(...)+\n 逐字节一致。
            append_private_jsonl_records(side_effect_path, [report], sort_keys=False)
        except OSError:
            return

    # 便捷方法

    def log_create_task(
        self,
        task_id: str,
        user_id: str,
        channel: str,
        details: dict[str, Any] | None = None,
    ) -> AuditEntry:
        """记录创建任务。"""
        return self.log(
            LogParams(
                action=AuditAction.CREATE_TASK,
                user_id=user_id,
                channel=channel,
                target_type="task",
                target_id=task_id,
                details=details,
            )
        )

    def log_dispatch(
        self,
        task_id: str,
        user_id: str,
        channel: str,
        details: dict[str, Any] | None = None,
    ) -> AuditEntry:
        """记录调度操作。"""
        return self.log(
            LogParams(
                action=AuditAction.DISPATCH,
                user_id=user_id,
                channel=channel,
                target_type="task",
                target_id=task_id,
                details=details,
            )
        )

@dataclass(frozen=True)
class AuditTaskUpdateRequest:
    """bundle for audit task status transitions."""

    task_id: str
    user_id: str
    channel: str
    status_before: str
    status_after: str
    details: dict[str, Any] | None = None


@dataclass(frozen=True)
class AuditAccessDeniedRequest:
    """bundle for audit denied events."""

    action: AuditAction | str
    user_id: str
    channel: str
    target_type: str
    target_id: str
    reason: str


@dataclass(frozen=True)
class AuditErrorRequest:
    """bundle for audit error events."""

    action: AuditAction | str
    user_id: str
    channel: str
    target_type: str
    target_id: str
    error: str


def _log_update_task(
    self,
    request: AuditTaskUpdateRequest | None = None,
    *,
    task_id: str = "",
    user_id: str = "",
    channel: str = "",
    status_before: str = "",
    status_after: str = "",
    details: dict[str, Any] | None = None,
) -> AuditEntry:
    request = request or AuditTaskUpdateRequest(task_id, user_id, channel, status_before, status_after, details)
    return self.log(
        LogParams(
            action=AuditAction.UPDATE_TASK,
            user_id=request.user_id,
            channel=request.channel,
            target_type="task",
            target_id=request.task_id,
            details={
                "status_before": request.status_before,
                "status_after": request.status_after,
                **(request.details or {}),
            },
        )
    )


def _log_access_denied(
    self,
    request: AuditAccessDeniedRequest | None = None,
    *,
    action: AuditAction | str = "",
    user_id: str = "",
    channel: str = "",
    target_type: str = "",
    target_id: str = "",
    reason: str = "",
) -> AuditEntry:
    request = request or AuditAccessDeniedRequest(action, user_id, channel, target_type, target_id, reason)
    return self.log(
        LogParams(
            action=request.action,
            user_id=request.user_id,
            channel=request.channel,
            target_type=request.target_type,
            target_id=request.target_id,
            status=AuditStatus.DENIED,
            details={"reason": request.reason},
        )
    )


def _log_error(
    self,
    request: AuditErrorRequest | None = None,
    *,
    action: AuditAction | str = "",
    user_id: str = "",
    channel: str = "",
    target_type: str = "",
    target_id: str = "",
    error: str = "",
) -> AuditEntry:
    request = request or AuditErrorRequest(action, user_id, channel, target_type, target_id, error)
    return self.log(
        LogParams(
            action=request.action,
            user_id=request.user_id,
            channel=request.channel,
            target_type=request.target_type,
            target_id=request.target_id,
            status=AuditStatus.ERROR,
            details={"error": request.error},
        )
    )


AuditLogger.log_update_task = _log_update_task
AuditLogger.log_access_denied = _log_access_denied
AuditLogger.log_error = _log_error

_SHARED_LOGGERS: dict[str, AuditLogger] = {}
_SHARED_LOGGERS_LOCK = threading.Lock()


# LLM: 只有配置的审计文件恰为该 owner 的规范路径 <owner>/logs/audit/audit.jsonl 时才带可信根（根锚定锁、按原合同轮转）；
#   根取自 owner home 路径事实，不从配置路径反推，自定义路径保持旧行为；home 根或 owner 身份解析不出时同样不带根。
# 函数用途: 返回该配置的规范 owner 根（审计文件不是规范路径时返回 None）。
def _canonical_audit_root(config: object) -> Path | None:
    from ..user_space.home_layout import home_paths
    from ..user_space.home_root import configured_home_root
    from ..user_space.owner_resolver import owner_identity_from_config, resolve_owner_home_location

    try:
        base = home_paths(configured_home_root(config))
        owner = resolve_owner_home_location(base.root, owner_identity_from_config(config)).owner_home_dir
    except (OSError, ValueError):
        return None
    root = Path(os.path.abspath(owner))
    log_file = Path(os.path.abspath(resolve_audit_paths(config).log_file))
    return root if log_file == root / "logs" / "audit" / "audit.jsonl" else None


# LLM: 同一审计路径在进程内只保留一个 AuditLogger（按日分段等实例状态不分裂）；特权工具审计与管理员入口共用。
#   生产写者经此取得规范 owner 根，可达原有轮转（A11）；自定义路径不带根，行为不变。
# 函数用途: 按 config.audit_log_path 取进程内共享的审计记录器。
def shared_audit_logger(config: object) -> AuditLogger:
    key = str(getattr(config, "audit_log_path", "") or "")
    with _SHARED_LOGGERS_LOCK:
        logger = _SHARED_LOGGERS.get(key)
        if logger is None:
            logger = AuditLogger(config, root=_canonical_audit_root(config))
            _SHARED_LOGGERS[key] = logger
        return logger


# 函数用途: 测试钩子，清掉进程内共享的审计记录器（换临时审计路径时用）。
def reset_shared_audit_loggers() -> None:
    with _SHARED_LOGGERS_LOCK:
        _SHARED_LOGGERS.clear()


# LLM: 管理员动作与特权工具共用同一 AuditLogger 文件账（config.audit_log_path）；未配置审计路径或写入失败时返回
#   False 由调用方如实回报，不改变已提交动作的结果，也不把审计当成授权。details 只放计数/摘要，不放凭据。
#   logger_for 只供调用方注入同一共享记录器入口（agent_core 的 _logger_for 测试替身沿用）。
# 函数用途: 为一次管理员操作写一条 ADMIN_ACCESS 审计，返回是否已入账。
def audit_admin_action(
    config: object,
    *,
    user_id: str,
    channel: str,
    target_type: str,
    target_id: str,
    ok: bool,
    details: dict,
    logger_for: Callable[[object], object | None] = shared_audit_logger,
) -> bool:
    try:
        if config is None or not str(getattr(config, "audit_log_path", "") or ""):
            return False
        logger = logger_for(config)
        if logger is None or not logger.enabled:
            return False
        logger.log(LogParams(
            action=AuditAction.ADMIN_ACCESS,
            user_id=user_id or "admin",
            channel=channel or "admin",
            target_type=target_type,
            target_id=target_id,
            status=AuditStatus.SUCCESS if ok else AuditStatus.ERROR,
            details=details,
        ))
        return True
    except Exception:  # noqa: BLE001 - 审计失败如实回报给调用方，不覆盖已提交的动作结果
        return False


__all__ = ["AuditLogger", "AuditEntry", "AuditAction", "AuditStatus", "LogParams", "audit_admin_action",
           "reset_shared_audit_loggers", "shared_audit_logger"]
