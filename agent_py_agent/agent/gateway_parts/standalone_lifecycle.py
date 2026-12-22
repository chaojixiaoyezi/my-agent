# LLM: 同一Gateway独占原生命周期文件锁，原scope固定实际handle/FD，有限停机观察仍unknown。
# 模块用途: 防止两个服务同时占用同一Gateway，并在原state事务中保留有限停机事实。
from __future__ import annotations

import json
import os
import stat
import sys
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from ..common.nofollow_fs import read_bytes_beneath
from ..common.strict_json import load_strict_json
from .gateway_state_bounds import GATEWAY_STATE_MAX_BYTES, fit_or_refuse
from .io import (
    _flock_unlock,
    _open_private_lock_descriptor,
    _try_flock_exclusive,
    update_json_file_atomic,
)

# 只由实际guard登记原capture；公开handle属性不是可替换的锁来源。
_HELD = {}


# LLM: 该异常只表示真实锁争用或身份丢失，不能从它推断旧服务已排空。
# 类用途: 让公开入口明确拒绝重叠生命周期，避免启动第二个Gateway。
class StandaloneLifecycleUnavailable(RuntimeError):
    error_code = "GATEWAY_LIFECYCLE_UNAVAILABLE"


# LLM: 对象只能由standalone_lifecycle_guard出生；每次使用须与scope固定的原handle/FD相同。
# 类用途: 保存这次单进程服务实际持有的文件锁。
class StandaloneLifecycle:
    # LLM: 只保存已成功取锁的真实句柄，不从JSON或PID文件恢复持锁能力。
    # 函数用途: 捕获原句柄、路径与持锁进程，供最终状态事务复核。
    def __init__(self, handle, path: Path):
        self.handle, self.path, self.pid = handle, path, os.getpid()
        info = os.fstat(handle.fileno())
        self.signature = (info.st_dev, info.st_ino)

    # LLM: 每次末写先核原scope捕获的handle对象和FD仍有效，再核进程、no-follow路径与inode；同inode替换句柄也拒绝。
    # 函数用途: 确认当前服务仍持有自己最初取得的生命周期锁。
    def require_held(self) -> None:
        captured = _HELD.get(self)
        if captured is None:
            raise StandaloneLifecycleUnavailable("单进程生命周期锁已失效。")
        original_handle, original_descriptor = captured
        if (self.handle is not original_handle or original_handle.closed
                or self.pid != os.getpid() or original_handle.fileno() != original_descriptor):
            raise StandaloneLifecycleUnavailable("单进程生命周期锁已失效。")
        info = self.path.lstat()
        current = os.fstat(original_descriptor)
        if (not stat.S_ISREG(info.st_mode)
                or (info.st_dev, info.st_ino) != self.signature
                or (current.st_dev, current.st_ino) != self.signature):
            raise StandaloneLifecycleUnavailable("单进程生命周期锁路径已变化。")

    def set_aside(self, path: Path, error: Exception) -> None:
        """持锁即证明写这份记录的进程已退出。读不出的记录改名留作核查，不再挡住启动；责任仍从数据库和请求目录恢复。"""
        self.require_held()
        size = path.lstat().st_size
        kept = path.with_name(f"{path.name}.damaged-{time.time_ns()}")
        path.rename(kept)
        print(f"[gateway-run] damaged_record_set_aside file={path} bytes={size} kept_as={kept.name} "
              f"error_type={type(error).__name__} reason={error}", file=sys.stderr, flush=True)


# LLM: 共用原canonical锁/FD，POSIX只在原inode写诊断；512字节holder记录不授锁权，finally仍只释放原资源；联查生命周期测试。
# 函数用途: 独占单进程生命周期并为争用报告持锁PID；诊断失败不妨碍实际锁的获取与释放。
@contextmanager
def standalone_lifecycle_guard(root: Path):
    path = Path(os.path.abspath(root)) / "coordinator.lock"
    descriptor = _open_private_lock_descriptor(path)
    os.set_inheritable(descriptor, False)
    handle = os.fdopen(descriptor, "r+", encoding="utf-8")
    acquired = False
    lifecycle = StandaloneLifecycle(handle, path)
    try:
        acquired = _try_flock_exclusive(handle)
        if not acquired:
            holder_pid = None
            with suppress(Exception):
                handle.seek(0)
                payload = json.loads(handle.buffer.read(512))
                if isinstance(payload, dict) and type(payload.get("pid")) is int and payload["pid"] > 0:
                    holder_pid = payload["pid"]
            suffix = f"(lock_record_pid={holder_pid})" if holder_pid is not None else ""
            raise StandaloneLifecycleUnavailable(f"同一Gateway已有生命周期持锁者。{suffix}")
        _HELD[lifecycle] = (handle, descriptor)
        lifecycle.require_held()
        if os.name != "nt":
            with suppress(OSError):
                handle.seek(0)
                handle.truncate()
                handle.write(json.dumps({"pid": os.getpid(), "role": "standalone_gateway", "acquired_at": time.time()}) + "\n")
                handle.flush()
        yield lifecycle
    finally:
        _HELD.pop(lifecycle, None)
        try:
            if acquired and not handle.closed:
                _flock_unlock(handle)
        finally:
            handle.close()


# LLM: 仅在正常停止及原cleanup之后调用；原JSON事务内CAS完整前像及本代身份，有限观察永不签complete。
# 函数用途: 在现有state内保留真实启动身份和已观察循环结果，明确未接线责任库存仍未知。
def record_standalone_stop_observation(lifecycle, context, cleanup: dict) -> dict:
    lifecycle.require_held()
    if context.paths.root != lifecycle.path.parent:
        raise ValueError("停机观察必须绑定实际持锁的 Gateway 目录。")
    identity = dict(context.process_identity)
    if not identity or identity.get("pid") != os.getpid():
        raise ValueError("缺少本次服务的真实启动身份。")
    raw = read_bytes_beneath(context.paths.root, ("gateway_state.json",), max_bytes=GATEWAY_STATE_MAX_BYTES)
    before = load_strict_json(raw) if raw is not None else None
    if type(before) is not dict:
        raise ValueError("单进程终止状态不可读取。")
    if before.get("status") != "stopped" or before.get("process_identity") != identity:
        raise ValueError("单进程终止状态不属于当前正常停止代次。")
    expected = json.dumps(before, sort_keys=True, ensure_ascii=False, allow_nan=False)

    # LLM: updater在原state文件锁内执行；变化或锁身份丢失必须拒绝，不覆盖后继者状态。
    # 函数用途: 将有限停机观察与完整前像做一次CAS，不新建业务账。
    def update(current):
        lifecycle.require_held()
        if (read_bytes_beneath(context.paths.root, ("gateway_state.json",), max_bytes=GATEWAY_STATE_MAX_BYTES) != raw
                or json.dumps(current, sort_keys=True, ensure_ascii=False, allow_nan=False) != expected):
            raise ValueError("单进程终止状态已变化。")
        # GW-18/C1：合并后的新状态按写预算核对；超限抛 ValueError 子类，原文件逐字节保留。
        return fit_or_refuse({**current, "standalone_shutdown_observation": {
            "schema": "gateway_standalone_shutdown_observation.v1",
            "process_identity": identity,
            "process_started_at": context.process_started_at,
            "gateway_loops_joined": cleanup.get("drain_complete") is True,
            "complete": False,
            "unobserved_responsibilities": [
                "foreground", "compression", "control", "subagent", "background",
                "executor_tree", "external_producers",
            ],
        }})

    return update_json_file_atomic(context.paths.state, update, require_existing=True)
