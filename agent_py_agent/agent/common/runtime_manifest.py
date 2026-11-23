from __future__ import annotations

# LLM: 运行时清单只读本进程已加载的解释器与 SQLite 事实：不派生子进程、不读业务数据。
#   静态部分按进程缓存一次；GIL 实际状态每次现取，因为导入 C 扩展后 GIL 可能被重新启用。
#   清单进入 /status 与启动日志。SQLite 落在 WAL-reset 损坏缺陷范围内、或缺少本仓依赖的编译特性时，给出结构化告警码。
# 模块用途: 汇总 CPython 构建与 SQLite 版本、源码标识、编译选项，判定 WAL-reset 缺陷是否已修复（S0-1）。
import functools
import hashlib
import json
import platform
import sqlite3
import sys
import sysconfig

# SQLite WAL-reset 缺陷（sqlite.org/wal.html 第 11 节）影响 3.7.0–3.51.2；3.51.3 起修复，3.44.6 与 3.50.7 是同线回移植修复版。
_SQLITE_WAL_RESET_BACKPORT_FIXES = ((3, 44, 6), (3, 50, 7))
_SQLITE_WAL_RESET_MAINLINE_FIX = (3, 51, 3)
# 本仓直接依赖的编译特性：records 全文索引使用 fts5。
_SQLITE_REQUIRED_OPTIONS = ("ENABLE_FTS5",)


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
        },
        "sqlite": {
            "version": sqlite3.sqlite_version,
            "source_id": source_id,
            "compile_options": options,
            "compile_options_sha256": hashlib.sha256("\n".join(options).encode("utf-8")).hexdigest(),
            "wal_reset_fixed": sqlite_wal_reset_fixed(version),
        },
        "warnings": warnings,
    }


# LLM: 返回独立副本，调用方改动不污染缓存；gil_enabled 每次现取。
# 函数用途: 返回当前进程的运行时清单（解释器构建、实际 GIL、SQLite 事实与告警码）。
def runtime_manifest() -> dict:
    manifest = json.loads(json.dumps(_static_manifest()))
    manifest["python"]["gil_enabled"] = bool(getattr(sys, "_is_gil_enabled", lambda: True)())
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
