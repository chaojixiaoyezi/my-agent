from __future__ import annotations

# LLM: 运行时清单只读本进程已加载的解释器与 SQLite 事实：不派生子进程、不读业务数据。
#   静态部分按进程缓存一次；GIL 实际状态每次现取，因为导入 C 扩展后 GIL 可能被重新启用。
#   清单进入 /status 与启动日志。SQLite 落在 WAL-reset 或关文件丢锁缺陷范围内、或缺少本仓依赖的编译特性时，给出结构化告警码。
# 模块用途: 汇总 CPython 构建与 SQLite 版本、源码标识、编译选项，判定 WAL-reset 与关文件丢锁两个缺陷是否已修复（S0-1）。
import functools
import hashlib
import json
import os
import platform
import sqlite3
import sys
import sysconfig
import threading
from pathlib import Path

from .native_repairs import close_race_fixed, json_race_fixed

# SQLite WAL-reset 缺陷（sqlite.org/wal.html 第 11 节）影响 3.7.0–3.51.2；3.51.3 起修复，3.44.6 与 3.50.7 是同线回移植修复版。
_SQLITE_WAL_RESET_BACKPORT_FIXES = ((3, 44, 6), (3, 50, 7))
_SQLITE_WAL_RESET_MAINLINE_FIX = (3, 51, 3)
# 本仓直接依赖的编译特性：records 全文索引使用 fts5。
_SQLITE_REQUIRED_OPTIONS = ("ENABLE_FTS5",)
# S0-4：free-threaded 且 GIL 关闭时，启动入口已停掉的分配追踪（None 表示未发生）。
_TRACEMALLOC_GUARD_LOCK = threading.Lock()
_TRACEMALLOC_GUARD: str | None = None

_HUGE_PAGE_MODE_FILE = Path("/sys/kernel/mm/transparent_hugepage/enabled")
_GATEWAY_GLIBC_DEFAULTS = {"MALLOC_ARENA_MAX": "2", "MALLOC_TRIM_THRESHOLD_": "131072"}
_GATEWAY_MIMALLOC_DEFAULTS = {
    "MIMALLOC_ABANDONED_PAGE_PURGE": "1",
    "MIMALLOC_ABANDONED_RECLAIM_ON_FREE": "1",
    "MIMALLOC_MAX_SEGMENT_RECLAIM": "100",
    # 释放即归还：Linux 同负载对照峰值少 15–33%，完成量不变，CPU 多 1–12%；macOS 的 phys_footprint 会漏计归还后又用上的页，不作依据。
    "MIMALLOC_PURGE_DELAY": "0",
    "MIMALLOC_ARENA_PURGE_MULT": "2",
    # 不用透明大页，只在宿主设成 always 时生效：同工作量 50 窗两对峰值少 25–34%、停发后少 20–26%，CPU 多 1–2%。
    "MIMALLOC_ALLOW_THP": "0",
    "MIMALLOC_OS_TAG": "240",
}
GATEWAY_ONLY_MALLOC_ENV_VARS = (*_GATEWAY_GLIBC_DEFAULTS, *_GATEWAY_MIMALLOC_DEFAULTS, "MallocLargeCache")


# LLM: 判据只看实际 GIL：free-threaded 构建在导入 C 扩展后可能重新启用 GIL，此时追踪不再有死锁风险。
# 函数用途: 判断当前进程是否禁止分配追踪（free-threaded 且 GIL 关闭）。
def allocation_tracing_forbidden() -> bool:
    enabled = getattr(sys, "_is_gil_enabled", None)
    return enabled is not None and enabled() is False


# LLM: PYTHONTRACEMALLOC / -X tracemalloc 在任何线程启动前就打开追踪，进程内护栏来不及拦；入口第一步就停掉，
#   只在单线程阶段调用，不在运行期反复开关；结果进入运行时清单，由启动日志与 /status 报告。
# 函数用途: free-threaded 且 GIL 关闭时停止启动参数开启的分配追踪，返回处置结果或 None。
def refuse_free_threaded_tracemalloc() -> str | None:
    global _TRACEMALLOC_GUARD
    if not allocation_tracing_forbidden():
        return None
    # 本进程拒绝追踪，开关也不再沿环境传给子进程：launchd/systemd 直接拉起 gateway run 时不经过
    #   strip_free_threaded_tracemalloc（Neon P2-5）。
    os.environ.pop("PYTHONTRACEMALLOC", None)
    import tracemalloc

    if not tracemalloc.is_tracing():
        return None
    tracemalloc.stop()
    with _TRACEMALLOC_GUARD_LOCK:
        _TRACEMALLOC_GUARD = "stopped_free_threaded"
    return _TRACEMALLOC_GUARD


# LLM: 子进程与本进程是同一解释器构建；显式 PYTHON_GIL=1 时子进程 GIL 开启，保留调用方的追踪设置。
# 函数用途: 为将要拉起的 Gateway 子进程剥离 PYTHONTRACEMALLOC（free-threaded 构建且未强制开 GIL 时）。
def strip_free_threaded_tracemalloc(environment: dict) -> dict:
    if not sysconfig.get_config_var("Py_GIL_DISABLED") or environment.get("PYTHON_GIL") == "1":
        return environment
    return {key: value for key, value in environment.items() if key != "PYTHONTRACEMALLOC"}


def apply_gateway_allocator_defaults(environment: dict[str, str]) -> dict[str, str]:
    """为即将启动的 Gateway 进程补充分配器默认值，服务管理器的显式设置优先。"""
    for name, value in _GATEWAY_GLIBC_DEFAULTS.items():
        environment.setdefault(name, value)
    if sysconfig.get_config_var("Py_GIL_DISABLED") and environment.get("PYTHON_GIL") != "1":
        applies = {"MIMALLOC_OS_TAG": sys.platform == "darwin", "MIMALLOC_ALLOW_THP": _host_always_uses_huge_pages()}
        for name, value in _GATEWAY_MIMALLOC_DEFAULTS.items():
            if applies.get(name, True):
                environment.setdefault(name, value)
    return environment


# LLM: 开关经 prctl 对整个进程生效并随 fork 传给工具命令；madvise 宿主上网关本来就不用大页，关了只会拖慢 numpy 这类自己申请大页的命令。
# 函数用途: 判断宿主是否把透明大页设成 always；macOS 和不带大页的内核没有这个文件。
def _host_always_uses_huge_pages() -> bool:
    return _HUGE_PAGE_MODE_FILE.exists() and "[always]" in _HUGE_PAGE_MODE_FILE.read_text()


# LLM: 回移植只修同一 minor 线（3.44.x 自 3.44.6、3.50.x 自 3.50.7）；其余版本必须不低于 3.51.3。
# 函数用途: 判断给定 SQLite 版本是否已包含 WAL-reset 损坏缺陷的修复。
def sqlite_wal_reset_fixed(version: tuple[int, ...]) -> bool:
    version = tuple(version[:3])
    if version >= _SQLITE_WAL_RESET_MAINLINE_FIX:
        return True
    return any(version[:2] == fixed[:2] and version >= fixed for fixed in _SQLITE_WAL_RESET_BACKPORT_FIXES)


@functools.lru_cache(maxsize=1)
def _static_manifest() -> dict:
    connection = sqlite3.connect(":memory:")
    try:
        source_id = str(connection.execute("SELECT sqlite_source_id()").fetchone()[0])
        options = sorted(str(row[0]) for row in connection.execute("PRAGMA compile_options"))
    finally:
        connection.close()
    option_names = {option.split("=", 1)[0] for option in options}
    threadsafe = next((option.split("=", 1)[1] for option in options if option.startswith("THREADSAFE=")), "")
    version = tuple(sqlite3.sqlite_version_info)
    warnings = []
    if not sqlite_wal_reset_fixed(version):
        warnings.append("sqlite_wal_reset_affected")
    if not close_race_fixed(source_id):
        warnings.append("sqlite_close_race_affected")
    if not json_race_fixed():
        warnings.append("json_dumps_race_affected")
    warnings.extend(f"sqlite_missing_option:{name}" for name in _SQLITE_REQUIRED_OPTIONS if name not in option_names)
    if threadsafe == "0":
        warnings.append("sqlite_not_threadsafe")
    return {
        "python": {
            "version": platform.python_version(),
            "implementation": platform.python_implementation(),
            "compiler": platform.python_compiler(),
            "free_threaded_build": bool(sysconfig.get_config_var("Py_GIL_DISABLED")),
            "abiflags": str(getattr(sys, "abiflags", "")),
            "soabi": str(sysconfig.get_config_var("SOABI") or ""),
            "with_mimalloc": bool(sysconfig.get_config_var("WITH_MIMALLOC")),
            "platform": f"{sys.platform}-{platform.machine()}",
            "json_dumps_race_fixed": json_race_fixed(),
        },
        "sqlite": {
            "version": sqlite3.sqlite_version,
            "source_id": source_id,
            "compile_options": options,
            "compile_options_sha256": hashlib.sha256("\n".join(options).encode("utf-8")).hexdigest(),
            "wal_reset_fixed": sqlite_wal_reset_fixed(version),
            "close_race_fixed": close_race_fixed(source_id),
        },
        "warnings": warnings,
    }


# LLM: 返回独立副本，调用方改动不污染缓存；gil_enabled 每次现取，GIL 开启（GIL 构建或扩展导入时重新打开）只追加告警码，不拒绝启动。
# 函数用途: 返回当前进程的运行时清单（解释器构建、实际 GIL、SQLite 事实与告警码）。
def runtime_manifest() -> dict:
    manifest = json.loads(json.dumps(_static_manifest()))
    manifest["python"]["gil_enabled"] = bool(getattr(sys, "_is_gil_enabled", lambda: True)())
    if manifest["python"]["gil_enabled"]:
        manifest["warnings"].append("python_gil_enabled")
    with _TRACEMALLOC_GUARD_LOCK:
        guard = _TRACEMALLOC_GUARD
    manifest["python"]["tracemalloc_guard"] = guard
    if guard is not None:
        manifest["warnings"].append("tracemalloc_refused_free_threaded")
    manifest["status"] = "warning" if manifest["warnings"] else "ok"
    return manifest


# LLM: /status 是公开页：只给版本、源码标识与编译选项摘要，不展开完整选项列表。
# 函数用途: 生成 /status 使用的运行时清单摘要。
def runtime_manifest_status() -> dict:
    manifest = runtime_manifest()
    sqlite_facts = manifest["sqlite"]
    sqlite_facts["compile_option_count"] = len(sqlite_facts.pop("compile_options"))
    return manifest


if __name__ == "__main__":
    print(json.dumps(runtime_manifest(), ensure_ascii=False, indent=2, sort_keys=True))
