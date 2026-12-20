# 模块用途: 管理分桶目录的路由清单和旧布局退役标记。
from __future__ import annotations

import json
import os
import re
import stat
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from threading import local

from .json_io import locked_json_path
from .nofollow_fs import open_directory_beneath, read_bytes_beneath, write_text_atomic_beneath

_SCANDIR_BY_FD = os.scandir in os.supports_fd

ROUTING_MANIFEST_NAME = ".dir-routing.json"
_ROUTING_SCHEMA = "sharded_dir_routing.v1"
_BUCKET_NAME = re.compile(r"[0-9a-f]{2}\Z")
# 当前分桶清单的协议版本。
_ROUTING_VERSION_COUNT = 2
# 每个线程最多保留的清单快照数量。
_ROUTING_CACHE_MAX_ENTRIES_COUNT = 128
# 分桶清单的最大可读字节数。
_ROUTING_MANIFEST_MAX_BYTES = 4096
class _RoutingCacheLocal(local):
    def __init__(self) -> None:
        self.states: OrderedDict[Path, tuple[tuple[int, int, int, int], dict | None]] = OrderedDict()


# 清单缓存随线程释放，读写均不争用全局锁。
_routing_cache = _RoutingCacheLocal()


# 函数用途: 从已验证的十六进制标识取一级分桶名。
def hex_prefix_bucket(hex_id: str) -> str:
    return hex_id[:2].lower()


# 函数用途: 判断目录名是否是规范的两位小写十六进制分桶。
def is_hex_bucket_name(name: str) -> bool:
    return _BUCKET_NAME.fullmatch(name) is not None


# 函数用途: 取得普通单链接清单的缓存身份。
def _manifest_signature(path: Path) -> tuple[int, int, int, int]:
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise OSError("routing manifest is not a single-link regular file")
    return metadata.st_dev, metadata.st_ino, metadata.st_mtime_ns, metadata.st_size


# 函数用途: 解码并校验清单，只保留可安全复制的协议字段。
def _decode_routing_state(raw: bytes) -> dict | None:
    try:
        state = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(state, dict) or state.get("schema") != _ROUTING_SCHEMA:
        return None
    version = state.get("version")
    if type(version) is not int or version < _ROUTING_VERSION_COUNT:
        return None
    if (state.get("strategy") != "hash_prefix_2" or type(state.get("legacy_flat_empty")) is not bool
            or type(state.get("marked_empty_at")) not in (type(None), int, float)):
        return None
    return {key: state.get(key) for key in ("schema", "version", "strategy", "legacy_flat_empty", "marked_empty_at")}


# LLM: 只有同一文件身份的快照可复用；打开或读取期间换版时保留双读，下一次重新检查。
# 函数用途: 有界读取路由清单，向调用者返回独立快照。
def read_routing_state(root: Path) -> dict | None:
    path = root / ROUTING_MANIFEST_NAME
    try:
        signature = _manifest_signature(path)
        cache = _routing_cache.states
        cached = cache.get(path)
        if cached is not None and cached[0] == signature:
            cache.move_to_end(path)
            return cached[1].copy() if cached[1] is not None else None
        raw = read_bytes_beneath(root, (ROUTING_MANIFEST_NAME,), max_bytes=_ROUTING_MANIFEST_MAX_BYTES)
        if raw is None or _manifest_signature(path) != signature:
            return None
    except (OSError, ValueError):
        return None
    state = _decode_routing_state(raw)
    _cache_routing_state(path, signature, state)
    return state.copy() if state is not None else None


def _cache_routing_state(
    path: Path, signature: tuple[int, int, int, int], state: dict | None
) -> None:
    cache = _routing_cache.states
    cache[path] = signature, state
    cache.move_to_end(path)
    if len(cache) > _ROUTING_CACHE_MAX_ENTRIES_COUNT:
        cache.popitem(last=False)


# 函数用途: 以原子替换发表清单，只有完成确认后才记录退役时间。
def _write_routing_state(root: Path, strategy: str, *, empty: bool) -> dict:
    state = {
        "schema": _ROUTING_SCHEMA,
        "version": _ROUTING_VERSION_COUNT,
        "strategy": strategy,
        "legacy_flat_empty": empty,
        "marked_empty_at": time.time() if empty else None,
    }
    write_text_atomic_beneath(root, (ROUTING_MANIFEST_NAME,), json.dumps(state))
    path = root / ROUTING_MANIFEST_NAME
    _cache_routing_state(path, _manifest_signature(path), state.copy())
    return state


# 函数用途: 将路由锁放在根旁，锁的初始化不会沿已替换的归档根进入其它位置。
def _routing_lock_path(root: Path) -> Path:
    return root.with_name(f".{root.name}{ROUTING_MANIFEST_NAME}")


# LLM: 命中已有清单时不持锁；首次发表和退役共用同一把路径锁；协调器只包持久写叶，门内不获取锁。
# 函数用途: 初始化分桶清单，保留已发表的退役标记。
def ensure_routing_manifest(
    root: Path, *, strategy: str, commit: Callable[[Callable[[], dict]], dict] | None = None,
) -> dict:
    state = read_routing_state(root)
    if state is not None:
        return state
    with locked_json_path(_routing_lock_path(root), blocking=commit is None, birth_commit=commit):
        state = read_routing_state(root)
        if state is not None:
            return state
        if commit is not None:
            return commit(lambda: _write_routing_state(root, strategy, empty=False))
        return _write_routing_state(root, strategy, empty=False)


# 函数用途: 清单不可用或尚未标记退役时允许查找旧布局。
def legacy_fallback_enabled(root: Path) -> bool:
    state = read_routing_state(root)
    return state is None or state["legacy_flat_empty"] is not True


# LLM: 退役标记发表后根里又出现平铺条目（回滚到不认识分桶的旧版本写入、或从备份恢复）时由维护撤销标记，
#   读者与维护重新兼容旧布局；平铺条目处理完后，下一轮完整扫描再发表标记（T8-03）。锁忙时抛 BlockingIOError，留给下一轮。
# 函数用途: 撤销已发表的旧布局退役标记。
def clear_legacy_flat_empty_mark(root: Path, *, strategy: str) -> None:
    with locked_json_path(_routing_lock_path(root), blocking=False):
        if not legacy_fallback_enabled(root):
            _write_routing_state(root, strategy, empty=False)


# LLM: 只能对所有写者均已切换分桶的目录调用；路径锁只保护清单发表，写者不会再产生旧格式条目。
#   已按预算完成整轮的调用者可以传入同一根FD的身份，避免在最后一片重新扫描整个根。
# 函数用途: 确认目录根下没有旧条目后发表退役标记。
def confirm_and_mark_legacy_flat_empty(
    root: Path, *, strategy: str, is_legacy_entry: Callable[[os.DirEntry], bool],
    scanned_root: os.stat_result | None = None,
) -> bool:
    if not legacy_fallback_enabled(root):
        return True
    metadata = scanned_root
    if metadata is None:
        try:
            if _SCANDIR_BY_FD:
                descriptor = open_directory_beneath(root, (), require_dir_fd=True)
                try:
                    with os.scandir(descriptor) as entries:
                        if any(is_legacy_entry(entry) for entry in entries):
                            return False
                    metadata = os.fstat(descriptor)
                finally:
                    os.close(descriptor)
            else:
                metadata = root.lstat()
                if not stat.S_ISDIR(metadata.st_mode):
                    return False
                with os.scandir(root) as entries:
                    if any(is_legacy_entry(entry) for entry in entries):
                        return False
        except FileNotFoundError:
            return False
    with locked_json_path(_routing_lock_path(root), blocking=False):
        current = root.lstat()
        if (not stat.S_ISDIR(current.st_mode)
                or (metadata.st_dev, metadata.st_ino) != (current.st_dev, current.st_ino)):
            return False
        if legacy_fallback_enabled(root):
            _write_routing_state(root, strategy, empty=True)
    return True
