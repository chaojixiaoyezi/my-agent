"""本进程用的 SQLite 和 JSON 编码器是否带修复；运行时带了修复模块却没用上，就说清楚并停下。"""
from __future__ import annotations

import os
import sys
import sysconfig
from collections.abc import Sequence
from importlib import import_module

# 3.25.0 起的 SQLite 关数据库文件时，会抹掉同一进程里另一个线程刚加上的文件锁，别的进程随后能写坏这个库。
# 上游 2026-12-09 才修（cb28ed859d），还没有发行版带上；scripts/build_sqlite_module.py 给 3.53.1 打了同一补丁，
# 并按 SQLite 的约定把源码标识末四位改成 lock。以后换成自带修复的版本时，把那一版的源码标识加进来。
REPAIRED_SQLITE_SOURCE_IDS = frozenset({
    "2026-05-05 10:34:17 c88b22011a54b4f6fbd149e9f8e4de77658ce58143a1af0e3785e4e64751lock",
})
# 自由线程的 3.14 里，一个线程 json.dumps 时另一个线程改同一个 dict 或 list，整个进程段错误；上游只在 3.15 修了
# （gh-116738）。同一个 wheel 里的 _json 打了这处补丁，并留下这个常量供辨认。
REPAIRED_JSON_MARK = "gh_116738"
_REFUSAL = (
    "NATIVE_REPAIR_NOT_LOADED：随包的 SQLite/JSON 修复模块没有生效，继续运行可能写坏数据库或突然崩溃，所以没有启动。"
    "请重新安装当前版本的 my-agent，再重新启动。原因：{reason}"
)

# 停服务的命令照常执行：模块坏了也得能先停下来再重装，更新程序同样靠它们停旧版。它们只有一个线程、做完就退，碰不到这两个缺陷。
_STOP_COMMANDS = frozenset({
    ("gateway", "stop"), ("gateway", "supervisor-stop"), ("supervisor", "stop"), ("adapter", "stop"),
})


# Windows 不走这段 unix 文件锁代码，没有这个缺陷。
def close_race_fixed(source_id: str) -> bool:
    return os.name == "nt" or source_id in REPAIRED_SQLITE_SOURCE_IDS


def loaded_sqlite_source_id() -> str:
    import sqlite3

    connection = sqlite3.connect(":memory:")
    try:
        return str(connection.execute("SELECT sqlite_source_id()").fetchone()[0])
    finally:
        connection.close()


# 看 json 模块手里实际拿着的编码器，不看文件在不在：json 若在钩子之前就被导入，用的仍是解释器自带的那份。
def json_race_fixed() -> bool:
    if sys.version_info >= (3, 15) or not sysconfig.get_config_var("Py_GIL_DISABLED"):
        return True
    from json.encoder import c_make_encoder

    module = sys.modules.get("_json")
    return module is not None and REPAIRED_JSON_MARK in vars(module) and c_make_encoder is module.make_encoder


# 每个 my-agent 命令都先过这里：网关、适配器、终端和派工进程写的是同一批库，任何一个用错都会写坏大家的数据。
# 没装修复模块的开发环境照常启动，由运行时清单给出告警码。
def refuse_unrepaired_runtime(argv: Sequence[str]) -> None:
    stopping = not _STOP_COMMANDS.isdisjoint(zip(argv, argv[1:], strict=False))
    try:
        source_id = loaded_sqlite_source_id()
        import_module("_json")  # json 自己会吞掉这个导入错误，悄悄换成慢几十倍的纯 Python 编码器。
    except ImportError as exc:
        if stopping:  # 库文件坏了：撤掉启动钩子，这一次改用解释器自带的那份。
            sys.meta_path.remove(sys.modules["my_agent_sqlite"].RepairedModuleFinder)
            return
        raise SystemExit(_REFUSAL.format(reason=f"模块加载失败，{exc}")) from exc
    json_fixed = json_race_fixed()
    if stopping or (close_race_fixed(source_id) and json_fixed):
        return
    from importlib.metadata import distributions

    if any(distributions(name="my-agent-sqlite")):
        raise SystemExit(_REFUSAL.format(reason=f"实际加载的 SQLite 是 {source_id}，JSON 编码器带修复：{json_fixed}"))
