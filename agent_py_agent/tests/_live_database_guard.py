# LLM: 钩子只记录不抛错：产品代码常吞掉 OSError，抛了也看不见；由 conftest 在每条测试完整收尾之后取走并判失败。
#   每个 audit 事件都会进来一次（大文件约一两百万次，大半是 id()），快路只比较事件名和文件名后缀。
# 模块用途: 发现产品代码用普通描述符打开本进程连过的 SQLite 文件。
"""活库防线：产品代码不能用普通描述符打开本进程连过的 SQLite 主库或它的 -shm。

POSIX 上关闭任一同 inode 描述符，会释放本进程对它的全部记录锁。SQLite 不知道锁没了，别的进程随后可以删 WAL、截短 -shm，
网关就会死于 SIGBUS。这种错误在测试里几乎从不报错，所以在打开那一刻记下调用位置，让这条测试失败。

不算违规的打开：新建文件（O_EXCL，还没有人能锁它）、O_PATH（关闭时内核不动记录锁）、测试代码自己的打开、只是名字像库的
文件、当前线程正独占这个库（代次锁 EX 或换库门，那时本进程没有连接也不会新开），以及 _PROVEN 里写明理由的几处。
Windows 用句柄锁，没有这个问题，不装钩子。
"""
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from urllib.parse import unquote

from agent_py_agent.agent.io.sqlite_probe import is_sqlite_file
from agent_py_agent.agent.path_access_policy import directory_real_path
from agent_py_agent.agent.runtime_db import recovery_guard

_SUFFIXES = (".db", ".sqlite3", ".sqlite", ".cepack", "-shm")
_HARMLESS_FLAGS = os.O_EXCL | getattr(os, "O_PATH", 0)
_PACKAGE = "/agent_py_agent/"
# (文件, 函数) -> 为什么那时不可能有连接。新增一项之前要能证明同样的事。
_PROVEN = {
    ("cli/prepare_runtime_db_rollback.py", "_projection_journal_profile"): "离线回退命令，网关已停；打开前核对过本进程没有句柄",
    ("cli/prepare_runtime_db_rollback.py", "_probe_channel_projection_locks"): "离线回退命令，网关已停；换库门刚核对过没有连接",
    ("agent/common/offline_data_modes.py", "open_entry"): "安装器自己的进程，网关已停",
    ("agent/user_space/storage_rebind.py", "_stamp"): "只由导出命令调用，网关已停；还有 -wal、-shm、-journal 就拒绝",
    ("agent/io/sqlite_recovery.py", "_build_projection_candidate"): "候选库的名字只有本线程知道，唯一的连接刚关闭",
    ("agent/conversation/checkpoint_offset_store.py", "_require_header"): "只在 Windows 上这样读库头，那里用句柄锁",
}
# 导入时抓好的底层函数；测试把 os 上的同名属性换掉也影响不到这些引用。
_ABSPATH, _REALPATH, _LEXISTS = os.path.abspath, os.path.realpath, os.path.lexists
_IS_SQLITE_FILE = is_sqlite_file


# 函数用途: 从 sqlite3.connect 的参数（路径或 file: URI）取出库文件的绝对路径。
def _database_path(database) -> str:
    text = os.fsdecode(database)
    if text.startswith("file:"):
        text = unquote(text[5:].partition("?")[0])
        text = "/" + text.lstrip("/") if text.startswith("/") else text
    return text if text.startswith("/") else _ABSPATH(text)


# LLM: 从内向外第一个属于本仓库包的帧决定归属：测试代码（包括替身里转调的真 open）不算产品。
# 函数用途: 返回这次打开的产品调用栈 [(包内路径, 行号, 函数名)]；不是产品打开时返回空表。
def _product_stack(frame) -> list[tuple[str, int, str]]:
    stack = []
    while frame is not None and len(stack) < 8:
        source = frame.f_code.co_filename.rpartition(_PACKAGE)[2]
        if source.startswith(("agent/", "cli/")):
            stack.append((source, frame.f_lineno, frame.f_code.co_name))
        elif source.startswith("tests/") and source != "tests/_kept_view.py":  # 看记录的那层替身只是转手，真正打开的是它的调用者
            break
        frame = frame.f_back
    return stack


# LLM: os.open 的 audit 事件不带 dir_fd，只能从调用帧持有的整数里找目录描述符；一个都对不上时退回按文件名比对。
# 函数用途: 还原被打开的库主文件可能的绝对路径；还原不了时返回空表。
def _candidates(main: str, opener) -> list[str]:
    if main.startswith("/"):
        return [main]
    found = [_ABSPATH(main)] if _LEXISTS(main) else []
    for value in tuple(opener.f_locals.values()):
        folder = directory_real_path(value) if type(value) is int and value > 2 else None
        if folder is not None and _LEXISTS(path := os.fsdecode(folder) + "/" + main):
            found.append(path)
    return found


# 函数用途: 当前线程是否正独占这个库（代次锁 EX 或换库门）。
def _owned(path: str) -> bool:
    me = (os.getpid(), threading.current_thread())
    return any(holder == me and _REALPATH(held) == path
               for held, holder in list(recovery_guard._EXCLUSIVE_PATHS.items()))


# 函数用途: 文件内容是不是 SQLite 库；正被别的线程换代时按是处理。
def _is_database(path: str) -> bool:
    try:
        return _IS_SQLITE_FILE(Path(path))
    except BlockingIOError:
        return True


class LiveDatabaseGuard:
    """记住本进程连过哪些库，记下产品代码对它们的普通打开。"""

    def __init__(self) -> None:
        self._connected: dict[str, None] = {}
        self._opened: dict[str, None] = {}
        self._installed = False

    # LLM: audit 钩子装上就卸不掉；conftest 可能以两个模块名各导入一次，只装一次。
    # 函数用途: 开始监视本进程，直到进程结束。
    def install(self) -> None:
        if self._installed or os.name == "nt":
            return
        self._installed = True
        connected, inspect = self._connected, self._inspect

        def watch(event, args):
            if event == "open":
                name, _mode, flags = args
                if type(name) is str and name.endswith(_SUFFIXES) and not flags & _HARMLESS_FLAGS:
                    inspect(name, sys._getframe(1))
            elif event == "sqlite3.connect":
                connected[_database_path(args[0])] = None

        sys.addaudithook(watch)

    def _inspect(self, name: str, opener) -> None:
        stack = _product_stack(opener)
        if (not stack or os.name == "nt"  # 测试把平台换成 Windows 时，产品走的是没有这个问题的那条路
                or any((source, function) in _PROVEN for source, _line, function in stack)):
            return
        main = name.removesuffix("-shm")
        connected = self._connected
        paths = _candidates(main, opener)
        if not paths:
            leaf = "/" + main.rpartition("/")[2]
            paths = [path for path in list(connected) if path.endswith(leaf)]
        for path in paths:
            real = _REALPATH(path)
            if (path in connected or real in connected) and not _owned(real) and _is_database(real):
                where = " <- ".join(f"{source}:{line} {function}" for source, line, function in stack)
                self._opened[f"{real}{'-shm' if main != name else ''}\n    {where}"] = None

    # 函数用途: 取走上次之后新记下的违规打开。
    def take(self) -> list[str]:
        if not self._opened:
            return []
        found = list(self._opened)
        for item in found:
            self._opened.pop(item)
        return found


LIVE_DATABASES = LiveDatabaseGuard()


# 函数用途: 生成报错文字：打开了哪个文件、调用位置、后果和该改用什么。
def direct_open_message(opened: list[str], nodeid: str) -> str:
    return (f"测试 {nodeid} 期间，产品代码用普通描述符打开了本进程连过的 SQLite 文件：\n  " + "\n  ".join(opened) + "\n"
            "POSIX 上关闭这个描述符会释放本进程在该文件上的全部 SQLite 锁，别的进程随后可以删 WAL、截短 -shm，网关会死于 SIGBUS。\n"
            "改用：\n"
            "  身份、属主、权限、大小：os.stat(..., follow_symlinks=False) 或 nofollow_fs.stat_regular_file_beneath\n"
            "  库头：持有连接时 io.sqlite_probe._opened_sqlite_header；只问是不是库 io.sqlite_probe.is_sqlite_file\n"
            "  要主库的原字节：io.sqlite_probe.read_sqlite_file\n"
            "  新建库文件：io.sqlite_scope.ensure_private_sqlite_birth 或 ensure_private_sqlite_beneath\n"
            "  备份、摘要、换库必须读原字节：先持 runtime_db_generation_guard(exclusive=True) 或 sqlite_connections_locked_out\n"
            "确实不可能有连接的离线命令：在 tests/_live_database_guard.py 的 _PROVEN 里写明理由。")
