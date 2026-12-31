# LLM: 仅管理显式prefix；清理限同uid、无tty和已核出生身份，Linux x86_64可走pidfd系统调用，绝不裸PID发信号。
# 模块用途: 离线校验和原子升级，先暂停守望与排空服务，再精准清理本安装遗留脚本，最后恢复原服务。
from __future__ import annotations

import argparse
import contextvars
import ctypes
import errno
import fcntl
import getpass
import hashlib
import json
import math
import os
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, suppress
from pathlib import Path
from typing import NamedTuple

SCHEMA = "my-agent.private-release.v1"
MARKER = ".my-agent-private-install.json"
_UPDATE_ORPHAN_OBSERVATIONS = contextvars.ContextVar('private_release_update_orphan_observations', default=None)


# LLM: 默认工作目录只由产品 owner resolver 决定；安装器不得另建 owner home 外的工作区或扩大权限。
# 函数用途: 返回该安装下本地主用户的默认工作目录，保持 WorkspaceOnly 和原 TUI 首装语义。
def workspace_path(prefix: Path) -> Path:
    from agent_py_agent.agent.user_space.owner_resolver import resolve_owner_home

    return resolve_owner_home(prefix / "data").home_dir


# LLM: 校验所有发行成员及链接目标；manifest 是构建记录，不读取任何用户运行目录。
# 函数用途: 安装前检查完整性、架构与发行包格式，坏包不能切换 current。
def verify(root: Path) -> dict:
    manifest = json.loads((root / "release.json").read_text(encoding="utf-8"))
    if manifest.get("schema") != SCHEMA or not re.fullmatch(r"[A-Za-z0-9_.-]+", manifest["version"]):
        raise ValueError("不支持的发行包格式或版本")
    if os.uname().machine != manifest["architecture"]:
        raise ValueError("安装包 CPU 架构与本机不匹配")
    layout = manifest.get("python_layout")
    if layout is not None and (not isinstance(layout, str) or not re.fullmatch(r"python3\.\d+t?", layout)):
        raise ValueError("发行清单 python_layout 无效，请重新取得完整安装包")
    # 本安装器只安装自身所在载荷：发行只接受自由线程运行时；回滚旧 GIL 版由旧载荷自带的安装器执行，不经此处。
    if layout is not None and not layout.endswith("t"):
        raise ValueError(f"RELEASE_FREE_THREADING_REQUIRED：发行包运行时布局 {layout} 不是自由线程（python3.Xt），"
                         "拒绝安装；请改用 3.14t 运行时重新构建的安装包")
    actual = {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file() or path.is_symlink()}
    if actual != set(manifest["files"]) | {"release.json"}:
        raise ValueError("发行成员清单不完整或包含额外文件")
    for relative, expected in manifest["files"].items():
        path = root / relative
        if not path.resolve().is_relative_to(root.resolve()):
            raise ValueError(f"发行成员越界: {relative}")
        if "link" in expected:
            if not path.is_symlink() or os.readlink(path) != expected["link"]:
                raise ValueError(f"发行链接损坏: {relative}")
        elif not path.is_file() or path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != expected["sha256"]:
            raise ValueError(f"发行文件校验失败: {relative}")
    return manifest


# LLM: 同版本已装目录可能被运行期写入 __pycache__/*.pyc（不在清单内），同版本回滚的严格校验因此失败。只删清单外、位于真实
#   __pycache__ 目录（不跟随链接）里的普通 .pyc 文件并移除随之变空的 __pycache__，随后照旧全量严格校验；清单内文件、链接与
#   任何其它额外文件一律不动，交给 verify 失败关闭。调用方已持安装锁并确认没有本安装进程在运行。
# 函数用途: 把已安装发行目录里运行期生成的字节码清回清单形状，返回删除的相对路径（排序）。
def prune_runtime_bytecode(root: Path, manifest: dict) -> list[str]:
    listed = set(manifest["files"]) | {"release.json"}
    removed = []
    for directory, subdirectories, names in os.walk(root, followlinks=False):
        subdirectories[:] = [name for name in subdirectories if not os.path.islink(os.path.join(directory, name))]
        if os.path.basename(directory) != "__pycache__":
            continue
        for name in names:
            path = Path(directory) / name
            relative = str(path.relative_to(root))
            if relative in listed or not name.endswith(".pyc") or not stat.S_ISREG(path.lstat().st_mode):
                continue
            path.unlink()
            removed.append(relative)
        if not os.listdir(directory):
            os.rmdir(directory)
    return sorted(removed)


# LLM: 只用已校验安装包里的同名成员补回缺失或内容不符的清单内文件与链接，逐个原子替换；清单外的文件不动，仍由随后的 verify 拒绝。
#   调用方已持安装锁并确认没有本安装进程在运行，且两边 release.json 逐字节相同。
# 函数用途: 重装同一版本时修好坏掉的已装文件，返回补回的相对路径。
def restore_damaged_files(target: Path, bundle: Path, manifest: dict) -> list[str]:
    restored = []
    for relative, expected in manifest["files"].items():
        path = target / relative
        if "link" in expected:
            if path.is_symlink() and os.readlink(path) == expected["link"]:
                continue
        elif (path.is_file() and not path.is_symlink()
                and hashlib.sha256(path.read_bytes()).hexdigest() == expected["sha256"]):
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        replacement = path.with_name(f".restore-{os.getpid()}")
        shutil.copy2(bundle / relative, replacement, follow_symlinks=False)
        os.replace(replacement, path)
        restored.append(relative)
    return restored


# 只发现本发行的真实 exe。清理和阻断切换均须再核实程序归属。
# 函数用途: 兼容返回排序PID集合；无proc的平台没有Linux观察结果。
def active_processes(prefix: Path) -> list[int]:
    running = []
    try:
        entries = list(Path('/proc').iterdir())
    except FileNotFoundError:
        return running
    for entry in entries:
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            executable = (entry / "exe").resolve(strict=True)
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        if executable.is_relative_to(prefix / "releases"):
            running.append(int(entry.name))
    return sorted(running)


# LLM: 只消费本prefix exe发现结果；读不到stat的PID不猜为后台，最后active_processes仍拒绝版本切换。
# 函数用途: 返回按PID排序的父进程、终端与完整命令行诊断，不发信号。
def inspect_active_processes(prefix: Path) -> list[dict]:
    rows = [_process_details(pid) for pid in active_processes(prefix)]
    return sorted((row for row in rows if row is not None), key=lambda row: row['pid'])


def _process_argv(pid):
    try:
        raw = Path(f'/proc/{pid}/cmdline').read_bytes().rstrip(b'\0')
    except OSError:  # absent: 命令行不可读，不能据此排除本安装进程。
        return []
    return raw.split(b'\0') if raw else []


def _command_text(argv):
    return b' '.join(argv).decode('utf-8', errors='replace').strip()


# LLM: stat从comm的最后右括号取内核位置；无法读出的样本不当无终端，父命令行可缺失。
# 函数用途: 取得一条公开进程详情，供安装诊断与脚本父进程检查。
def _process_parent_tty(pid):
    try:
        state = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        return int(state[1]), int(state[4])
    except (OSError, ValueError, IndexError):  # absent: 无法核对父进程和终端，不能当作无终端。
        return None


def _process_details(pid):
    if (status := _process_parent_tty(pid)) is None:
        return None
    ppid, tty = status
    return {'pid': pid, 'ppid': ppid, 'tty_nr': tty, 'interactive': tty != 0,
        'cmdline': _command_text(_process_argv(pid)), 'parent_cmdline': _command_text(_process_argv(ppid))}


def _process_snapshot(pid):
    try:
        entry = Path(f'/proc/{pid}')
        state = (entry / 'stat').read_text().rsplit(')', 1)[1].split()
        return (entry.stat().st_uid, str((entry / 'exe').resolve(strict=True)), state[19], int(state[4])), int(state[1])
    except (OSError, ValueError, IndexError):  # absent: 无法核对内核身份，不能发信号。
        return None, None


def _process_identity(pid):
    return _process_snapshot(pid)[0]


def _wrapper_identity(pid, prefix, identity=None):
    if pid <= 1 or pid in (os.getpid(), os.getppid()):
        return None
    identity = identity or _process_identity(pid)
    if identity is None or identity[0] != os.getuid() or identity[3] != 0 or Path(identity[1]).name not in ('bash', 'sh', 'dash'):
        return None
    try:
        argv = _process_argv(pid)
        arguments = [value.decode('utf-8') for value in argv[1:] if value]
        while arguments and re.fullmatch(r'-[euxv]+', arguments[0]):
            arguments.pop(0)
        if arguments and arguments[0] == '--':
            arguments.pop(0)
        if not arguments or arguments[0].startswith('-'):
            return None
        script = _argument_file(pid, arguments[0])
    except UnicodeDecodeError:  # absent: 非 UTF-8 参数不能证明是本安装的包装脚本。
        return None
    return identity if _installation_file(prefix, script) else None


def _argument_file(pid, value):
    path = Path(f'/proc/{pid}/cwd') / os.fsdecode(value)
    return path.resolve() if path.is_file() else None


def _installation_file(prefix, script, *, data_only=False):
    if not script:
        return False
    data = (prefix / 'data').resolve()
    if script.is_relative_to(data):
        return data.stat().st_uid == os.getuid()
    return not data_only and script.is_relative_to(prefix)


def _command_entry(argv):
    """解释器这一行的入口，返回（脚本，模块名或命令串）。入口后面的都是那个程序自己的数据，不能拿来认亲。"""
    args = iter(argv[1:])
    for arg in args:
        if arg == b'--':
            return next(args, b''), b''
        if not arg.startswith(b'-'):
            return arg, b''
        if arg == b'--check-hash-based-pycs' or re.fullmatch(br'-[^cmWX-]*[WX]', arg):
            next(args, None)
        elif code := re.match(br'-[^cmWX-]*[cm](.*)', arg, re.DOTALL):
            return b'', code[1] or next(args, b'')
        elif arg == b'-':
            break
    return b'', b''


def _command_script(pid, argv):
    script, _ = _command_entry(argv)
    return _argument_file(pid, script) if script else None


def _belongs_to_installation(prefix, pid, argv, status):
    """调用方已确认本进程的 exe。只看入口是不是我们的，再看最多八级父进程；解释器自己不算脚本。"""
    def matches(process, args):
        return (not args or b'agent_py_agent' in _command_entry(args)[1]
                or _installation_file(prefix, _command_script(process, args)))

    if status is None or status[1]:
        return None  # 不能发信号，也不能据此放行切换。
    if matches(pid, argv):
        return True
    parent = status[0]
    for _ in range(8):
        if parent <= 1:
            break
        pid = parent
        identity, parent = _process_snapshot(pid)
        if identity is None:
            break
        if Path(identity[1]).is_relative_to(prefix / 'releases'):
            if matches(pid, _process_argv(pid)):
                return True
        elif _wrapper_identity(pid, prefix, identity) is not None:
            return True
    return False


def _borrower_notice(pid, argv):
    return (f"没有停 PID {pid}：{_command_text(argv)[:200]}。它用着本安装自带的 Python，"
            "但不是 my-agent 的程序；它会继续用旧版目录，方便时请自己重启它。")


def _blocking_pids(prefix: Path, *, polling=False) -> tuple[list[int], bool]:
    busy, interactive = [], False
    for pid in active_processes(prefix):
        status = _process_parent_tty(pid)
        if _belongs_to_installation(prefix, pid, _process_argv(pid), status) is not False:
            busy.append(pid)
            interactive |= bool(status and status[1])
    return busy, polling and bool(busy) and not interactive


def _installer_ancestors():
    chain, pid = {os.getpid(), os.getppid()}, os.getppid()
    while pid > 1 and len(chain) < 256:
        status = _process_parent_tty(pid)
        if status is None or status[0] in chain:
            break
        pid = status[0]
        chain.add(pid)
    return chain


# LLM: 直接扫/proc补齐此刻没有解释器子进程的休眠包装脚本（旧逻辑只经子进程PPID发现会漏）；归属仍只由_wrapper_identity
#   证明（同uid、无tty、shell首个脚本参数是prefix内真实文件），bash -c、共享脚本、交互shell和excluded内PID一律不选。
# 函数用途: 返回可交给pidfd安全停止的本安装休眠包装脚本PID到出生身份的映射。
def _sleeping_wrapper_targets(prefix, excluded):
    try:
        pids = sorted(int(entry.name) for entry in Path('/proc').iterdir() if entry.name.isdigit())
    except FileNotFoundError:
        return {}
    targets = {}
    for pid in pids:
        if pid not in excluded and (identity := _wrapper_identity(pid, prefix)) is not None:
            targets[pid] = identity
    return targets


def _orphan_targets(prefix, rows):
    targets = {}
    for row in rows:
        pid = row['pid']
        identity = _process_identity(pid)
        if (identity is None or identity[0] != os.getuid() or identity[3] != 0
                or not Path(identity[1]).is_relative_to(prefix / 'releases')):
            continue
        current, argv = _process_parent_tty(pid), _process_argv(pid)
        owned = _belongs_to_installation(prefix, pid, argv, current)
        if not owned:
            if owned is False and _UPDATE_ORPHAN_OBSERVATIONS.get() is None and _MAIN_INSTALL_OPTIONS.get() is None:
                print(_borrower_notice(pid, argv), flush=True)
            continue
        parent = _wrapper_identity(row['ppid'], prefix) if current[0] == row['ppid'] else None
        if parent is not None and _process_parent_tty(pid) == current and _process_identity(pid) == identity:
            targets.setdefault(row['ppid'], parent)
        targets[pid] = identity
    return targets


# LLM: 只消费调用方已打开且核验身份的pidfd；优先Python接口，仅Linux x86_64/amd64允许424，不使用裸PID。
# 函数用途: 给安全进程句柄发送信号，兼容便携Python缺少接口，并保留内核退出及权限错误。
def _send_pidfd_signal(descriptor: int, sig: int) -> None:
    if hasattr(signal, 'pidfd_send_signal'):
        signal.pidfd_send_signal(descriptor, sig)
        return
    if sys.platform != 'linux' or os.uname().machine not in ('x86_64', 'amd64'):
        raise ValueError('缺少安全pidfd信号接口，请手动停止后重试')
    syscall = ctypes.CDLL(None, use_errno=True).syscall
    syscall.restype = ctypes.c_long
    if syscall(424, int(descriptor), int(sig), None, 0) < 0:
        error = ctypes.get_errno()
        if error == errno.ESRCH:
            raise ProcessLookupError(error, os.strerror(error))
        raise OSError(error, os.strerror(error))


# LLM: 优先os.pidfd_open，便携Python缺接口时仅Linux x86_64/amd64经434号syscall打开句柄；ESRCH但目标身份仍在时按缺安全句柄拒绝。
# 函数用途: 打开指定PID的安全内核句柄，进程已消失抛ProcessLookupError，平台或内核不支持抛ValueError。
def _open_pidfd(pid: int) -> int:
    if hasattr(os, 'pidfd_open'):
        return os.pidfd_open(pid)
    if sys.platform != 'linux' or os.uname().machine not in ('x86_64', 'amd64'):
        raise ValueError(f'缺少安全pidfd进程句柄，未自动终止 PID {pid}，请手动停止后重试')
    syscall = ctypes.CDLL(None, use_errno=True).syscall
    syscall.restype = ctypes.c_long
    descriptor = int(syscall(434, int(pid), 0))
    if descriptor < 0:
        error = ctypes.get_errno()
        if error == errno.ESRCH:
            if _process_identity(pid) is not None:
                raise ValueError(f'缺少安全pidfd进程句柄，未自动终止 PID {pid}，请手动停止后重试')
            raise ProcessLookupError(error, os.strerror(error))
        if error in (errno.ENOSYS, errno.EPERM, errno.EINVAL):
            raise ValueError(f'缺少安全pidfd进程句柄，未自动终止 PID {pid}，请手动停止后重试')
        raise OSError(error, os.strerror(error))
    return descriptor


def _signal_process(prefix, pid, identity, sig, sleeping=False):
    if _process_identity(pid) != identity:
        return None
    try:
        descriptor = _open_pidfd(pid)
        try:
            if _process_identity(pid) != identity:
                return None
            # 同代进程可换入口、工作目录或父进程，不能沿用发现时的停止权限。
            status, argv = _process_parent_tty(pid), _process_argv(pid)
            if Path(identity[1]).is_relative_to(prefix / 'releases'):
                if not _belongs_to_installation(prefix, pid, argv, status):
                    return None
            elif not status or status[1] or not _wrapper_identity(pid, prefix, identity):
                return None
            notice = _cleanup_notice(prefix, pid, status[0], argv, sleeping)
            _send_pidfd_signal(descriptor, sig)
            return notice
        finally:
            os.close(descriptor)
    except ProcessLookupError:  # absent: 打开或发送时这一代已退出，没有发出信号。
        return None


def _same_generation(pid, identity):
    if (current := _process_identity(pid)) is not None:
        return current[2] == identity[2]
    # stat 暂不可读不证明退出；进程消失或已成僵尸时 exe 才消失。
    try:
        Path(f'/proc/{pid}/exe').stat()
        return True
    except (FileNotFoundError, ProcessLookupError):  # absent: 进程已无执行映像。
        return False


def _wait_for_processes(targets, timeout):
    deadline = time.monotonic() + timeout
    while any(_same_generation(pid, identity) for pid, identity in targets.items()):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.05, remaining))


def _cleanup_notice(prefix, pid, ppid, argv, sleeping):
    label = '已清理本安装休眠包装脚本' if sleeping else '已清理遗留后台进程'
    line = f"{label}：PID {pid} PPID {ppid} ({_command_text(argv) or 'unknown'})"
    if _installation_file(prefix, _command_script(pid, argv), data_only=True):
        line += '。这个不会自己回来，需要的话请重新拉起'
    return line


# LLM: 在原服务停止命令之后调用（旧CLI失败/超时亦然）；先同uid无tty包装器再子进程，超时才KILL，未退出不谎报成功。
#   休眠包装脚本另经/proc直接发现；本轮父子关系已变的旧PPID与安装器祖先链不经直接扫描升级为目标，留给最终安装阻断。
# 函数用途: 清理本安装残留旧解释器并打印PID/PPID/命令行，返回原诊断供更新回执使用。
def cleanup_orphan_background_processes(prefix: Path, *, timeout: float = 1.5) -> list[dict]:
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0:
        raise ValueError('进程清理超时必须是非负有限数')
    prefix = prefix.resolve()
    rows = [row for row in inspect_active_processes(prefix) if not row['interactive']]
    targets = _orphan_targets(prefix, rows)
    moved = {row['ppid'] for row in rows
             if (current := _process_parent_tty(row['pid'])) is not None and current[0] != row['ppid']}
    sleeping = _sleeping_wrapper_targets(prefix, _installer_ancestors() | moved | set(targets))
    targets = {**sleeping, **targets}
    excluded = {pid: targets.pop(pid) for pid in sorted(_reused_update_pids(prefix, targets))}
    notices = {}
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid, identity in tuple(targets.items()):
            if line := _signal_process(prefix, pid, identity, sig, pid in sleeping):
                notices[pid] = line
            elif sig == signal.SIGTERM or _same_generation(pid, identity):
                del targets[pid]
        _wait_for_processes(targets, timeout)
    remaining = [pid for pid, identity in {**targets, **excluded}.items() if _same_generation(pid, identity)]
    for pid in targets:
        if pid not in remaining:
            print(notices[pid])
    if remaining:
        raise ValueError(f'遗留后台进程清理未完成，活动 PID: {remaining}')
    return [row for row in rows if row['pid'] in targets]


# 更新切换前的有界沉降：每轮先等短命脚本自然退出，再按原边界清理；2轮×(0.5秒+2×0.5秒)≈3秒上限。
_UPDATE_SETTLE_PASSES = 2
_UPDATE_SETTLE_WAIT_SECONDS = 0.5
_UPDATE_SETTLE_POLL_SECONDS = 0.1
_UPDATE_SETTLE_CLEANUP_TIMEOUT = 0.5
# 离线更新停服务命令的子进程上限：gateway stop 自带3秒宽限后强杀，15秒覆盖旧CLI冷启动；启动命令另沿原上限。
_UPDATE_STOP_COMMAND_TIMEOUT_SECONDS = 15
# measured: 12-26 三个二十六万份旧文件的人一起转，35 到 89 秒；网关开门以前最多转 900 秒，加上自己启动约一分钟。就绪、退出或报错都会马上返回，不会等满。
# 离线更新等新网关就绪的上限：第一次启动要先把旧文件接进数据库。
_UPDATE_START_READY_SECONDS = 1200


# LLM: 仅--update路径在安装锁内调用；出现交互(tty)进程立即返回，不等待也不发信号；清理沿原同uid、无tty、出生身份与pidfd边界，
#   不扩大到外部父进程。是否放行仍由调用方按返回的PID判定，清理失败只作诊断返回。
# 函数用途: 收敛停服务与切换之间新出现的本安装非交互后台进程，返回仍活动的PID与最后一次清理错误。
def _settle_update_background(prefix: Path) -> tuple[list[int], BaseException | None]:
    cleanup_error = None
    for _ in range(_UPDATE_SETTLE_PASSES):
        deadline = time.monotonic() + _UPDATE_SETTLE_WAIT_SECONDS
        while True:
            pids, waiting = _blocking_pids(prefix, polling=True)
            if not waiting:
                return pids, cleanup_error
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(_UPDATE_SETTLE_POLL_SECONDS, remaining))
        try:
            cleanup_orphan_background_processes(prefix, timeout=_UPDATE_SETTLE_CLEANUP_TIMEOUT)
        except (OSError, ValueError) as error:
            cleanup_error = error
    return _blocking_pids(prefix)[0], cleanup_error


def _busy_installation_error(prefix, pids, cleanup_error=None, *, final=False):
    # 枚举后进程可能退出或脱离终端。只用最后一轮核实的集合决定是否阻断及提示谁。
    observed = {row['pid']: row for row in inspect_active_processes(prefix)}
    missing = set(pids) - observed.keys()
    if missing:
        missing.intersection_update(active_processes(prefix))
    borrowers = {pid: argv for pid, row in observed.items()
                 if _belongs_to_installation(prefix, pid, argv := _process_argv(pid), (row['ppid'], row['tty_nr'])) is False}
    pids = sorted((observed.keys() - borrowers.keys()) | missing)
    if final or pids:
        for pid, argv in borrowers.items():
            print(_borrower_notice(pid, argv), flush=True)
    if not pids:
        return None
    rows = [observed[pid] for pid in pids if pid in observed]
    details = '; '.join(f"PID {row['pid']} ({row['cmdline'] or 'unknown'})" if row['ppid'] in borrowers else
        f"PID {row['pid']} PPID {row['ppid']} ({row['cmdline'] or 'unknown'})"
        + (f" 父进程: {row['parent_cmdline']}" if row.get('parent_cmdline') else '') for row in rows)
    cleanup = f"；自动清理未完成：{cleanup_error}" if cleanup_error is not None else ''
    parents = sorted({row['ppid'] for row in rows if row['ppid'] > 1} - borrowers.keys())
    hint = (f"；下一步：用 ps -fp {','.join(map(str, parents))} 查看父进程" if parents
            else f"；下一步：用 ps -fp {','.join(map(str, pids))} 查看进程来源")
    return ValueError(f"请先退出本安装的 TUI 并停止 Gateway 后重试；活动 PID: {pids}；详情: {details}{cleanup}{hint}"
                      "，若为本安装目录外的常驻循环或 cron 任务，请先暂停它再重试更新")


# LLM: 启动入口固定解析安装记录；数据与配置是持久路径，-B 显式禁止隔离解释器在不可变版本写缓存。
#   默认注入 glibc 低碎片 Arena/Trim 阈值与 macOS MallocLargeCache=0，防止多线程大 JSON 解析后常驻内存虚高。
# 函数用途: 生成可在任意工作目录调用的启动器，用户的 HOME 不参与后续升级目标选择。
def launcher_text(prefix: Path) -> str:
    quoted = shlex.quote(str(prefix))
    return f'''#!/usr/bin/env bash
set -euo pipefail
umask 077
prefix={quoted}
release="$(readlink -f "$prefix/current")"
export MY_AGENT_HOME="$prefix/data"
export MY_AGENT_CONFIG="$prefix/data/config/agent_config.yaml"
export TMPDIR="$prefix/data/tmp"
export XDG_CACHE_HOME="$prefix/data/cache"
export PYTHONDONTWRITEBYTECODE=1
export PYTHONUTF8=1
export MALLOC_ARENA_MAX="${{MALLOC_ARENA_MAX:-2}}"
export MALLOC_TRIM_THRESHOLD_="${{MALLOC_TRIM_THRESHOLD_:-131072}}"
export MallocLargeCache="${{MallocLargeCache:-0}}"
export PATH="$release/runtime/bin:$PATH:$release/native"
if [ -z "${{SSL_CERT_FILE:-}}" ]; then
  if [ -f /etc/ssl/certs/ca-certificates.crt ]; then export SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
  else export SSL_CERT_FILE="$release/native/ca-certificates.crt"; fi
fi
unset PYTHONHOME PYTHONPATH
if [ "${{1:-}}" = "--release-info" ]; then
  exec "$release/runtime/bin/python3" -I -B -X utf8 -c 'import json,sys; d=json.load(open(sys.argv[1])); d.pop("files"); print(json.dumps(d,ensure_ascii=False,indent=2))' "$release/release.json"
fi
if [ "${{1:-}}" = "--version" ]; then
  exec "$release/runtime/bin/python3" -I -B -X utf8 -c 'import json,sys; print("my-agent " + json.load(open(sys.argv[1]))["version"])' "$release/release.json"
fi
if [ "${{1:-}}" = "--configure-model" ]; then
  exec "$release/runtime/bin/python3" -I -B -X utf8 "$release/configure.pyc" "$MY_AGENT_CONFIG"
fi
exec "$release/runtime/bin/python3" -I -B -X utf8 -m agent_py_agent "$@"
'''


# 已知旧出厂值才能迁移；其它自定义值保持不动。
_UPGRADEABLE_DEFAULTS = (
    ("gateway_http_max_request_workers", ("16", "64", "128"), "32"),
    ("gateway_http_max_outstanding_requests", ("128",), "256"),
    ("gateway_user_inflight_limit", ("50",), "128"),
    ("owner_agent_pool_max_agents", ("64",), "128"),
    ("background_admin_threads_per_owner", ("16",), "64"),
    ("background_threads_per_owner", ("4",), "2"),
    ("background_owner_workers", ("8", "32"), "128"),
    # 1117 出厂关着事件中心、维护分片 25 毫秒，1208 出厂让空闲线程留 30 秒；旧值留着，新版会反复轮询、多占内存。
    # 退回 1117 时它不认识 auto，会记一条提醒并用自己的出厂值，也就是这里换掉的旧值。
    ("gateway_event_hub_ring_events", ("0",), "auto"),
    ("gateway_event_fallback_poll_seconds", ("0.0", "0"), "auto"),
    ("retention_scan_slice_ms", ("25",), "75"),
    ("gateway_worker_idle_retire_seconds", ("30.0", "30"), "1.0"),
)
# 1117 出厂的五项，1208 起出厂已改，但 1208 的更新没有换掉老机器文件里的旧值：记忆搜索关着，写完文件不查语法，
# 工具清单一变提示词缓存就作废，压缩后每轮多带一万多 token，重启多等 15 秒。这里记 1117 随包的整段说明加键行的 SHA-256：
# 一字没动才是没人碰过的出厂值；换上的整段和 1208 随包的相同，所以退回去照样能读，以后管理员自己再关掉也不会被改回来。
_OLD_FACTORY_BLOCKS = {
    "enable_memory_search_tool": "cb75be2cfbca0614569fd7c676d851bce1d5543dd872ef511cdc2b94c4afec54",
    "enable_file_syntax_diagnostics": "69bbcccb077130881dca698e4bae59f423057daed04d68f4d399ad7ce7ec6bf2",
    "tool_discovery_cache_pin_enabled": "6baa7bf1f89acc154178af9d16643cb583b5dac6c08b00725d176acd742cc898",
    "compact_landmark_max_tokens": "402a37879a208f7d6be14ae8a412ee85bb8e4ccb505c898397c81aced46ff83f",
    "gateway_stop_timeout": "a4c84e63aff279914672d5032aa724478368dfc4f9950ea0b82c1d20df7ba4a4",
}
# 缺失键的值及中文说明取自发行模板，不复制一套出厂默认。
_NEW_CONCURRENCY_KEYS = (
    "gateway_http_control_lane_workers",
    "gateway_native_stream_max",
    "background_admin_threads_per_owner",
)
_RETIRED_KEYS = ("gateway_worker_process_count",)


# 只取顶层键自己的注释和键行，保留原位置，便于仅替换这一段。
def _config_block(lines: list[str], key: str) -> slice:
    pattern = re.compile(rf"^{re.escape(key)}[ \t]*:")
    for index in range(len(lines) - 1, -1, -1):
        if pattern.match(lines[index]):
            start = index
            while start > 0 and lines[start - 1].startswith("#"):
                start -= 1
            return slice(start, index + 1)
    return slice(0, 0)


# LLM: 只认 1117 随包的原文整段；换成模板的整段后摘要就对不上了，重复更新不会再动，管理员以后改成什么都保留。
# 函数用途: 把老机器文件里没人动过的 1117 出厂项换成本发行版的说明和值。
def _replace_old_factory_blocks(lines: list[str], template: list[str], replaced: list[str]) -> None:
    for key, digest in _OLD_FACTORY_BLOCKS.items():
        span = _config_block(lines, key)
        old = lines[span]
        bodies = [line.rstrip("\r\n") for line in old]
        new = template[_config_block(template, key)]
        if new and hashlib.sha256("\n".join(bodies).encode("utf-8")).hexdigest() == digest:
            # 同一个配置可混用 LF 和 CRLF：新说明沿用本段的行尾，键行保留原来的终止符（含文件末尾无换行）。
            newline, ending = old[0][len(bodies[0]):], old[-1][len(bodies[-1]):]
            lines[span] = [line + newline for line in new[:-1]] + [new[-1] + ending]
            replaced.append(f"{bodies[-1]} → {new[-1].partition(':')[2].strip()}")


# LLM: 同目录临时文件+fsync+os.replace，权限固定0600；异常清理临时文件且原件不动。
# 函数用途: 原子写回升级配置，避免中断留下半写文件或放宽配置权限。
def _atomic_write_config(config_path: Path, content: str) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=".agent_config.upgrade-", suffix=".tmp", dir=str(config_path.parent))
    replaced = False
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, config_path)
        replaced = True
    finally:
        if not replaced:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


# LLM: 只删退役零值及紧邻顶层注释；缩进#行可能是用户块标量内容，不能作为注释删除。
# 函数用途: 移除旧的gateway_worker_process_count零值配置。
def _remove_retired_keys(lines: list[str]) -> list[str]:
    remaining: list[str] = []
    for line in lines:
        body = line.rstrip("\r\n")
        for key in _RETIRED_KEYS:
            match = re.fullmatch(rf"{re.escape(key)}[ \t]*:[ \t]*(?P<value>[^\r\n#]*)(?:[ \t]*#.*)?", body)
            if match is not None and match.group("value").strip().strip("\"'") == "0":
                while remaining and remaining[-1].startswith("#"):
                    remaining.pop()
                break
        else:
            remaining.append(line)
    return remaining


# LLM: 只迁移列明旧出厂值、删除退役零值、补齐新键；其它设置、注释与行序不变。
#   重复升级无变化不写盘；非UTF-8明确告警并保留原件；失败向上抛且不破坏旧配置。
# 函数用途: 让已有机器在initialize_data升级入口获得本发行版并发默认，不覆盖用户配置。
def upgrade_existing_config_defaults(config_path: Path, template_content: str) -> None:
    try:
        original = config_path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        print(f"跳过并发配置迁移：{config_path} 不是 UTF-8 文本，原文件保持不变")
        return
    lines = original.splitlines(keepends=True)
    replaced: list[str] = []
    for key, old_values, new_value in _UPGRADEABLE_DEFAULTS:
        pattern = re.compile(rf"^(?P<prefix>{re.escape(key)}[ \t]*:[ \t]*)(?P<rest>[^\r\n]*)$")
        for index, line in enumerate(lines):
            body = line.rstrip("\r\n")
            match = pattern.fullmatch(body)
            if match is None:
                continue
            value = match.group("rest").partition("#")[0]
            if value.strip().strip("\"'") not in old_values:
                continue
            # 只替换标量，后面的空白、行内注释与行尾按原样接回。
            tail = match.group("rest")[len(value.rstrip()):]
            lines[index] = match.group("prefix") + new_value + tail + line[len(body):]
            replaced.append(f"{key}: {value.strip()} → {new_value}")
    lines = _remove_retired_keys(lines)
    template = template_content.splitlines()
    _replace_old_factory_blocks(lines, template, replaced)
    text = "".join(lines)
    appended = False
    for key in _NEW_CONCURRENCY_KEYS:
        if re.search(rf"^{re.escape(key)}[ \t]*:", text, re.M):
            continue
        block = template[_config_block(template, key)]
        if not block:
            print(f"跳过补齐并发配置项：发行包模板中没有 {key}")
            continue
        if not appended:
            if not text.endswith(("\n", "\r")):
                text += "\n"
            text += "\n# 以下并发配置项由安装升级自动补齐，值取自本发行版模板；修改后重启 Gateway 生效。\n"
            appended = True
        text += "\n".join(block) + "\n"
    if text != original:
        _atomic_write_config(config_path, text)
    if replaced:
        print("配置文件里没人改过的旧出厂值已换成新版的：" + "；".join(replaced), flush=True)


_FEISHU_PROGRESS_MIGRATION = 'feishu-progress-default-v1'


def _migrate_config_once(prefix: Path, release: Path, config: Path, migration: str, transform, *,
                         preserve_format: bool = False) -> None:
    """在原安装锁内一次采用明确的新默认；意图/完成均记原安装metadata，重试不重开用户false。"""
    marker = prefix / MARKER
    if not marker.exists():
        return
    record = json.loads(marker.read_text(encoding='utf-8'))
    migrations = record.get('config_migrations', {})
    if not isinstance(migrations, dict):
        raise ValueError('安装配置迁移记录损坏')
    previous = migrations.get(migration)
    if isinstance(previous, dict) and previous.get('phase') == 'completed':
        return
    if preserve_format:
        try:
            original = config.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            return  # upgrade_existing_config_defaults 已提示并保留非 UTF-8 原件。
    else:
        original = config.read_text(encoding='utf-8')
    before_hash = hashlib.sha256(original.encode('utf-8')).hexdigest()
    if previous is not None:
        if not isinstance(previous, dict) or previous.get('phase') != 'prepared':
            raise ValueError(f'配置迁移 {migration} 状态不可确认')
        if before_hash == previous.get('after_sha256'):
            completed = {**previous, 'phase': 'completed', 'completed_at': time.time()}
            _atomic_write_config(marker, json.dumps({**record, 'config_migrations': {**migrations,
                migration: completed}}, ensure_ascii=False, indent=2) + '\n')
            return
        if before_hash != previous.get('before_sha256'):
            raise ValueError(f'配置迁移 {migration} 期间配置已改变，保留原配置')
    updated, old, new = transform(original)
    prepared = {'phase': 'prepared', 'release': release.name, 'old_value': old,
        'new_value': new, 'before_sha256': before_hash,
        'after_sha256': hashlib.sha256(updated.encode('utf-8')).hexdigest(), 'prepared_at': time.time()}
    _atomic_write_config(marker, json.dumps({**record, 'config_migrations': {**migrations,
        migration: prepared}}, ensure_ascii=False, indent=2) + '\n')
    if updated != original:
        if preserve_format:
            from agent_py_agent.agent.settings.config_io import write_config_bytes_atomic_unlocked

            write_config_bytes_atomic_unlocked(config, updated.encode("utf-8"))
        else:
            _atomic_write_config(config, updated)
    completed = {**prepared, 'phase': 'completed', 'completed_at': time.time()}
    _atomic_write_config(marker, json.dumps({**record, 'config_migrations': {**migrations,
        migration: completed}}, ensure_ascii=False, indent=2) + '\n')


def migrate_feishu_progress_default(prefix: Path, release: Path, config: Path, template: str) -> None:
    if not re.search(r'^im_progress_cards_enabled:\s*true\s*(?:#.*)?$', template, re.M):
        return
    _migrate_config_once(prefix, release, config, _FEISHU_PROGRESS_MIGRATION, _progress_default_text)


def _progress_default_text(original: str):
    pattern = re.compile(r'^(?P<prefix>im_progress_cards_enabled[ \t]*:[ \t]*)(?P<value>[^#\r\n]*)(?P<tail>[^\r\n]*)$', re.M)
    matches = list(pattern.finditer(original))
    if len(matches) > 1:
        raise ValueError('飞书过程卡配置重复，未迁移')
    old = matches[0].group('value').strip().strip('"\'').lower() if matches else None
    if old not in (None, 'false', 'true'):
        raise ValueError('飞书过程卡配置不是布尔值，未迁移')
    if old == 'false':
        match = matches[0]
        value = match.group('value')
        replacement = match.group('prefix') + 'true' + value[len(value.rstrip()):] + match.group('tail')
        updated = original[:match.start()] + replacement + original[match.end():]
    elif old is None:
        updated = original.rstrip('\n') + '\n\n# 本次更新采用飞书过程卡默认；/verbose off可关闭当前会话。\nim_progress_cards_enabled: true\n'
    else:
        updated = original
    return updated, None if old is None else old == 'true', True


# 历次随包默认的 feishu_oauth_scopes（按发布顺序）。安装配置里恰好是其中之一，说明它是旧模板或旧版迁移
#   （v1 把 ["offline_access"] 换成当时的模板清单）写进去的未定制值，而不是部署者的选择。
_PREVIOUS_FEISHU_OAUTH_DEFAULTS = (
    ['offline_access'],
    ['offline_access', 'im:chat:read', 'im:message:readonly', 'im:message.p2p_msg:get_as_user',
     'im:message.group_msg:get_as_user'],
    ['offline_access', 'im:chat:read', 'im:chat:readonly', 'im:message:readonly', 'im:message.p2p_msg:get_as_user',
     'im:message.group_msg:get_as_user'],
)
_FEISHU_OAUTH_UNPIN_MIGRATION = 'feishu-oauth-default-scopes-v2'


def migrate_feishu_oauth_defaults(prefix: Path, release: Path, package: Path) -> None:
    """旧版默认 scope 清单改为不写，跟随当前版本默认；定制或空列表原样保留，不改授权/token。

    旧做法（v1）把模板清单写进安装配置，之后每次升级的新默认都被这份旧清单钉住。现在只删掉恰好等于某个旧版
    默认的那一项：本版按自己的默认申请，回退到上一版时它也按自己的默认（即原先写入的那份旧清单）运行。
    """
    from agent_py_agent.agent.settings.config_io import _strip_yaml_comment, parse_simple_yaml_text

    def parse_config(text):
        result = parse_simple_yaml_text(text)
        value = result.get('feishu_oauth_scopes')
        # 正式简化loader仅认Python式引号列表；旧YAML裸scope只在本次迁移
        # 按OAuth标识符的无转义语法核验，绝不将其它配置或复杂YAML重新解释。
        if isinstance(value, str) and value.startswith('[') and value.endswith(']'):
            items = value[1:-1].split(',')
            scopes = []
            for item in items:
                item = item.strip()
                if len(item) >= 2 and item[0] == item[-1] and item[0] in '\"\'':
                    item = item[1:-1]
                if not re.fullmatch(r'[A-Za-z0-9_:./-]+', item):
                    return result
                scopes.append(item)
            result['feishu_oauth_scopes'] = scopes
        return result

    config = prefix / 'data/config/capability_config.yaml'
    if not config.exists():
        return

    def transform(original):
        parsed = parse_config(original)
        old = parsed.get('feishu_oauth_scopes')
        if old not in _PREVIOUS_FEISHU_OAUTH_DEFAULTS:
            return original, old, old
        # 与正式配置读取共用标准库语法；只动这一项，其它行逐字不动。
        lines = original.splitlines(keepends=True)
        matches = [index for index, line in enumerate(lines)
                   if re.match(r'^feishu_oauth_scopes[ \t]*:', line)]
        if len(matches) != 1:
            raise ValueError('飞书授权scope配置重复或不可确认')
        index = matches[0]
        raw = lines[index]
        code = _strip_yaml_comment(raw).rstrip()
        if not code[code.index(':') + 1:].strip():
            items = []
            for cursor in range(index + 1, len(lines)):
                item_code = _strip_yaml_comment(lines[cursor]).rstrip()
                if not item_code.strip():
                    continue
                if not item_code.lstrip().startswith('- '):
                    break
                items.append((cursor, item_code))
            if len(items) != len(old):
                raise ValueError('飞书授权scope列表不能独立迁移')
            for cursor, item_code in items:
                # 原列表项退为注释/空行；保留其行尾注释和相邻字段注释。
                lines[cursor] = lines[cursor][len(item_code):].lstrip(' \t')
        # 原键行改为注释，写明旧值，便于部署者需要时原样写回定制清单。
        lines[index] = ('# 升级时移除旧版默认 feishu_oauth_scopes: ' + json.dumps(old, ensure_ascii=False)
                        + '（现跟随版本默认）' + raw[len(code):])
        updated = ''.join(lines)
        validated = parse_config(updated)
        if ('feishu_oauth_scopes' in validated
                or validated != {key: value for key, value in parsed.items() if key != 'feishu_oauth_scopes'}):
            raise ValueError('飞书授权scope迁移改变了其它配置，未写入')
        return updated, old, None

    _migrate_config_once(prefix, release, config, _FEISHU_OAUTH_UNPIN_MIGRATION, transform)


def migrate_feishu_history_default(prefix: Path, release: Path, package: Path) -> None:
    """旧模板的历史查询开关一次采用本次用户要求的新默认，后续显式关闭保持。"""
    config = prefix / 'data/config/capability_config.yaml'
    template = package / 'config/capability_config.yaml'
    if not config.exists() or not template.exists():
        return
    if not re.search(r'^feishu_chat_history_enabled:\s*true\s*(?:#.*)?$', template.read_text(encoding='utf-8'), re.M):
        return

    def transform(original):
        pattern = re.compile(r'^(?P<prefix>feishu_chat_history_enabled[ \t]*:[ \t]*)(?P<value>[^#\r\n]*)(?P<tail>[^\r\n]*)$', re.M)
        matches = list(pattern.finditer(original))
        if len(matches) > 1:
            raise ValueError('飞书历史查询开关重复，未迁移')
        old = matches[0].group('value').strip().strip('"\'').lower() if matches else None
        if old not in (None, 'false', 'true'):
            raise ValueError('飞书历史查询开关不是布尔值，未迁移')
        if old == 'false':
            match = matches[0]
            value = match.group('value')
            updated = (original[:match.start()] + match.group('prefix') + 'true'
                       + value[len(value.rstrip()):] + match.group('tail') + original[match.end():])
        elif old is None:
            updated = original.rstrip('\n') + '\n\n# 更新后默认提供飞书历史查询；实际读取仍核验本人/群权限。\nfeishu_chat_history_enabled: true\n'
        else:
            updated = original
        return updated, old, True

    _migrate_config_once(prefix, release, config, 'feishu-chat-history-default-v1', transform)


# 只认随包旧版的原文；不能凭 0 推断为出厂值，也不匹配缩进、引号或行内说明。
_HTTP_REUSE_MIGRATION = "model-http-reuse-default-v1"
_HTTP_REUSE_KEY = "model_http_max_idle_connections"
_HTTP_REUSE_COMMENT = (
    "# 主模型 HTTP 调用（Chat Completions/Anthropic 兼容接口）每条线路保留的空闲长连接上限，0~256。"
    "0 表示不复用连接（原行为）；大于 0 时同一服务商线路的回合复用 TCP/TLS 连接，空闲超过 60 秒自动关闭。"
)


def _legacy_http_default_line(lines: list[str]) -> int | None:
    """只允许唯一键紧跟旧注释，排除重复或改写的键。"""
    indices = [i for i, line in enumerate(lines)
               if ":" in line and line.split(":", 1)[0].lstrip("\ufeff").strip().strip("\"'") == _HTTP_REUSE_KEY]
    if len(indices) != 1 or indices[0] == 0:
        return None
    index = indices[0]
    if (lines[index - 1].rstrip("\r\n") == _HTTP_REUSE_COMMENT
            and lines[index].rstrip("\r\n") == f"{_HTTP_REUSE_KEY}: 0"):
        return index
    return None


def _legacy_http_template(prefix: Path, release: Path) -> bool:
    """核对旧发行清单中的模板，而非只看 current：中间版本可能已改为 64，但没有迁移既有配置。"""
    # 旧安装器首次初始化时也登记过程卡迁移，保留该次发行名。更早的安装没有这项时只核 current。
    record = json.loads((prefix / MARKER).read_bytes())
    progress = record.get("config_migrations", {}).get(_FEISHU_PROGRESS_MIGRATION)
    origin = progress.get("release") if isinstance(progress, dict) else None
    releases = prefix / "releases"
    source = _current_release_dir(prefix)
    if (isinstance(origin, str) and origin != release.name and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", origin)
            and (releases / origin).is_dir()):
        source = releases / origin
    if source is None:
        return False
    try:
        manifest = source / "release.json"
        if source.resolve().parent != releases or manifest.resolve() != manifest:
            return False
        row = json.loads(manifest.read_bytes())
        if row["schema"] != SCHEMA or row["version"] != source.name:
            return False
        templates = [(name, entry) for name, entry in row["files"].items() if re.fullmatch(
            r"runtime/lib/python3\.\d+t?/site-packages/agent_py_agent/config/agent_config\.yaml", name)]
        if len(templates) != 1:
            return False
        name, entry = templates[0]
        path = source / name
        if path.resolve() != path:
            return False
        data = path.read_bytes()
        return (hashlib.sha256(data).hexdigest() == entry["sha256"]
                and _legacy_http_default_line(data.decode("utf-8").splitlines()) is not None)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def migrate_model_http_default(prefix: Path, release: Path, config: Path, template: str) -> None:
    """只替换旧模板中的数字；检查完也记录未改动的选择，后续升级不重新解释用户意图。"""
    if f"{_HTTP_REUSE_KEY}: 64" not in template.splitlines():
        return

    def transform(original):
        lines = original.splitlines(keepends=True)
        index = _legacy_http_default_line(lines)
        if index is None or not _legacy_http_template(prefix, release):
            return original, None, None
        lines[index] = lines[index].replace(": 0", ": 64", 1)
        return "".join(lines), 0, 64

    _migrate_config_once(prefix, release, config, _HTTP_REUSE_MIGRATION, transform, preserve_format=True)


# LLM: 首装保留原owner目录权威；模板优先随包3.14/3.14t并兼容旧目录，更新不覆盖用户模型、凭据或路径。
# 函数用途: 初始化空白数据，已有配置通过受限的升级迁移入口更新。
def initialize_data(prefix: Path, release: Path, python_layout: str | None = None) -> None:
    config = prefix / "data" / "config" / "agent_config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    (prefix / "data/tmp").mkdir(exist_ok=True, mode=0o700)
    (prefix / "data/cache").mkdir(exist_ok=True, mode=0o700)
    workspace_path(prefix).mkdir(parents=True, exist_ok=True)
    lib = release / "runtime/lib"
    if python_layout is not None:
        package = lib / python_layout / "site-packages/agent_py_agent"
    else:
        preferred = [lib / name / "site-packages/agent_py_agent" for name in ("python3.14", "python3.14t")]
        candidates = [path for path in preferred if path.is_dir()]
        if not candidates:
            candidates = sorted((path for path in lib.glob("python3.*/site-packages/agent_py_agent") if path.is_dir()), reverse=True)
        package = candidates[0] if candidates else lib / "python3.14/site-packages/agent_py_agent"
    content = (package / "config" / "agent_config.yaml").read_text(encoding="utf-8")
    migrate_feishu_oauth_defaults(prefix, release, package)
    migrate_feishu_history_default(prefix, release, package)
    if config.exists():
        upgrade_existing_config_defaults(config, content)
        migrate_feishu_progress_default(prefix, release, config, content)
        migrate_model_http_default(prefix, release, config, content)
        return
    # 空工作区配置保留原 owner-home 权威；环境绑定 data 后无需另建外部目录或放宽权限。
    content = re.sub(r'^gateway_port:.*$', 'gateway_port: 18420', content, flags=re.M)
    with config.open("x", encoding="utf-8") as stream:
        stream.write(content)
    config.chmod(0o600)
    migrate_feishu_progress_default(prefix, release, config, content)


def _resolve_adoption_roots(prefix: Path) -> tuple[list[Path], object | None]:
    """解析本安装下的真实数据根目录与配置主 owner 身份，不创建目录或写盘。"""
    from agent_py_agent.agent.settings import load_config
    from agent_py_agent.agent.user_space.home_root import configured_home_root
    from agent_py_agent.agent.user_space.owner_resolver import owner_identity_from_config

    default_data = (prefix / "data").resolve()
    config_path = default_data / "config" / "agent_config.yaml"
    try:
        os.lstat(config_path)
    except FileNotFoundError:
        return [default_data], None
    try:
        config = load_config(config_path)
    except (UnicodeError, ValueError):
        return [default_data], None
    configured = configured_home_root(config, env={"MY_AGENT_HOME": str(default_data)})
    primary_root = Path(configured).expanduser().resolve() if configured else default_data
    # 配置已从默认根读出。接管器本身区分缺失和不可读，根以下仍逐段禁止跟链。
    roots = [primary_root] if primary_root == default_data else [primary_root, default_data]
    return roots, owner_identity_from_config(config)


def reconcile_runtime_db_generations_for_install(
    prefix: Path,
    *,
    version: str = "",
    previous_release: dict | None = None,
    candidate_release: dict | None = None,
) -> dict:
    """在停写切换 current 前，核对并接管本安装既有冷 owner 运行库的外置结果代际。"""
    from agent_py_agent.agent.runtime_db.offline_generation_adoption import (
        ADOPTION_RECEIPT_FILENAME,
        adopt_offline_runtime_db_generations,
        inspect_release_identity,
        record_adoption_discovery_error,
    )

    state_path = prefix / ADOPTION_RECEIPT_FILENAME
    current_link = prefix / "current"
    prev_ident = previous_release if previous_release is not None else inspect_release_identity(current_link)
    cand_ident = candidate_release
    if cand_ident is None and version:
        cand_ident = inspect_release_identity(prefix / "releases" / version)
    try:
        roots, primary_identity = _resolve_adoption_roots(prefix)
    except OSError as exc:
        record_adoption_discovery_error(
            state_path,
            home_root=prefix / "data",
            release_version=version,
            error=exc,
            previous_release=prev_ident,
            candidate_release=cand_ident,
            current_link_path=current_link,
        )
    return adopt_offline_runtime_db_generations(
        roots,
        primary_identity=primary_identity,
        state_path=state_path,
        release_version=version,
        raise_on_failure=True,
        previous_release=prev_ident,
        candidate_release=cand_ident,
        current_link_path=current_link,
    )


def _adoption_blocks_old_resume(prefix: Path, error: BaseException | None) -> bool:
    from agent_py_agent.agent.runtime_db.offline_generation_adoption import (
        ADOPTION_RECEIPT_FILENAME,
        adoption_state_blocks_old_resume,
    )

    return adoption_state_blocks_old_resume(
        prefix / ADOPTION_RECEIPT_FILENAME,
        error,
        current_link_path=prefix / "current",
    )


def _current_release_has_data_modes(prefix: Path) -> bool:
    try:
        files = _update_json_object(prefix / "current/release.json").get("files")
    except (OSError, ValueError):
        # absent: 旧清单不可读，无法确认已收紧，仍按原流程检查旧数据。
        return False
    module = "/agent_py_agent/agent/common/offline_data_modes.py"
    return isinstance(files, dict) and any(("/" + name).endswith((module, module + "c")) for name in files)


def _current_release_dir(prefix: Path) -> Path | None:
    current = prefix / "current"
    try:
        os.lstat(current)
    except OSError:
        return None
    try:
        return current.resolve(strict=True)
    except OSError:
        return None


# main()对同一bundle已全量校验后，经此作用域把清单与--update沉降开关交给install；保持install(bundle, prefix)两参调用形态，
# 既有替身按两参签名替换install，新增关键字从main传入会使其TypeError。
_MAIN_INSTALL_OPTIONS = contextvars.ContextVar('private_release_main_install_options', default=None)


# LLM: 只在main作用域内生效且绑定准确bundle路径；出作用域即复位，直接调用install不受影响。
# 函数用途: 以main已校验的清单与--update沉降开关调用install。
def _install_from_main(bundle: Path, prefix: Path, manifest: dict, *, settle_background_on_update: bool) -> dict:
    token = _MAIN_INSTALL_OPTIONS.set({'bundle': bundle, 'verified_manifest': manifest,
                                       'settle_background_on_update': settle_background_on_update,
                                       'stopped_prefix': prefix if settle_background_on_update else None})
    try:
        return install(bundle, prefix)
    finally:
        _MAIN_INSTALL_OPTIONS.reset(token)


def _stamp_staged_release(staging: Path, manifest: dict, started_ns: int) -> None:
    """归档时间已归零；只为本次校验通过且还未发布的副本写入安装时间。"""
    relative = "runtime/my-agent-release.json"
    if relative not in manifest["files"]:
        return  # 不给没有发行戳的旧包补造身份。
    member = manifest["files"][relative]
    failure = f"发行文件校验失败: {relative}"
    if ("link" in member or started_ns <= 0 or staging.parent.name != "releases"
            or staging.resolve(strict=True) != staging or staging.name != f".staging-{os.getpid()}"
            or staging.name == manifest["version"]):
        raise ValueError(failure)

    # 沿安装器拥有的目录逐级打开，不把校验过的路径再交给 utime 解析。
    # 不按组/其他写权限拒绝：umask 002 的主机上已装目录本就是 0775，拒绝会让每次更新都失败。
    with ExitStack() as stack:
        parent = None
        for directory in (staging.parent.parent, "releases", staging.name, "runtime"):
            parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, parent)
            info = os.fstat(parent)
            if info.st_uid != os.getuid():
                raise ValueError(failure)

        name = "my-agent-release.json"
        entry = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
            raise ValueError(failure)
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if not os.path.samestat(info, entry) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError(failure)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != member["sha256"]:
                raise ValueError(failure)
        if info.st_mtime_ns <= 0:
            os.utime(fd, ns=(started_ns, started_ns))
        stamped = (staging / relative).lstat()
        if not os.path.samestat(stamped, info) or stamped.st_mtime_ns <= 0:
            raise ValueError(failure)


# LLM: 修改范围限于标记安装目录；校验、版本冲突及活动PID均在切换前拒绝，新增详情不改变旧错误前缀。
#   verified_manifest仅供调用方已对同一bundle全量verify时跳过重复哈希；复制后的staging/已装目录仍全量校验且须与之相同。
#   settle_background_on_update仅--update停服务成功后开启：锁内对非交互本安装进程有界等待与再清理，默认立即阻断。
# 函数用途: 保留数据并原子切换不可变版本；阻断时展示PID/PPID/父命令行与下一步命令以定位遗留脚本。
def install(bundle: Path, prefix: Path, *, settle_background_on_update: bool = False,
            verified_manifest: dict | None = None) -> dict:
    from agent_py_agent.agent.runtime_db.offline_generation_adoption import (
        ADOPTION_RECEIPT_FILENAME,
        inspect_release_identity,
        record_activation_publication_failure,
        verify_and_settle_release_activation,
    )

    if (scoped := _MAIN_INSTALL_OPTIONS.get()) is not None and scoped['bundle'] == bundle:
        settle_background_on_update = settle_background_on_update or scoped['settle_background_on_update']
        if verified_manifest is None:
            verified_manifest = scoped['verified_manifest']
    manifest = verify(bundle) if verified_manifest is None else verified_manifest
    prefix = prefix.expanduser().resolve()
    if any(character in str(prefix) for character in "\n\r\0"):
        raise ValueError("安装路径不能包含控制字符")
    prefix.mkdir(parents=True, exist_ok=True)
    if prefix.stat().st_uid != os.getuid():
        raise ValueError("安装目录属于另一个账户，请使用目录所属账户安装和更新")
    marker = prefix / MARKER
    if not marker.exists() and any(path.name != ".install.lock" for path in prefix.iterdir()):
        raise ValueError("目标目录非空且不属于本安装器。首装请选择空目录；更新请核对原账号和原安装目录，不要清空现有目录。")
    with (prefix / ".install.lock").open("a") as lock, ExitStack() as held:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if settle_background_on_update:
            pids, cleanup_error = _settle_update_background(prefix)
        else:
            pids, cleanup_error = active_processes(prefix), None
        if pids and (busy := _busy_installation_error(prefix, pids, cleanup_error)):
            raise busy
        record = {"schema": SCHEMA, "prefix": str(prefix), "data": str(prefix / "data"), "workspace": str(workspace_path(prefix)), "owner_uid": os.getuid()}
        if marker.exists():
            existing = json.loads(marker.read_text(encoding="utf-8"))
            workspace = existing.get("workspace")
            if isinstance(workspace, str) and Path(workspace).is_absolute() and str(Path(workspace).resolve()) == record["workspace"]:
                existing["workspace"] = record["workspace"]
            if ({key: value for key, value in existing.items() if key != 'config_migrations'} != record
                    or not isinstance(existing.get('config_migrations', {}), dict)):
                raise ValueError("安装记录与目标路径不一致，请不要直接搬移运行中的安装目录")
            record = existing
        _atomic_write_config(marker, json.dumps(record, ensure_ascii=False, indent=2) + "\n")
        releases = prefix / "releases"
        releases.mkdir(exist_ok=True)
        target = releases / manifest["version"]
        if target.exists():
            if (target / "release.json").read_bytes() != (bundle / "release.json").read_bytes():
                raise ValueError("同版本已有不同内容，必须使用新的发行版本号")
            prune_runtime_bytecode(target, manifest)
            try:
                installed = verify(target)
            except ValueError as damage:
                restored = restore_damaged_files(target, bundle, manifest)
                print(f"已装的同一版本不完整（{damage}），已从安装包补回 {len(restored)} 个文件：{'、'.join(restored[:5])}", flush=True)
                installed = verify(target)
            if installed != manifest:
                raise ValueError("发行包在校验后已改变，请重新取得完整安装包")
        else:
            staging = releases / f".staging-{os.getpid()}"
            try:
                # 在复制前取时，避免精度较低的进程出生时间落在新版本戳之前。
                started_ns = time.time_ns()
                shutil.copytree(bundle, staging, symlinks=True)
                if verify(staging) != manifest:
                    raise ValueError("发行包在校验后已改变，请重新取得完整安装包")
                _stamp_staged_release(staging, manifest, started_ns)
                staging.rename(target)
            finally:
                if staging.exists():
                    shutil.rmtree(staging)
        previous_release = inspect_release_identity(prefix / "current")
        candidate_release = inspect_release_identity(target, manifest=manifest)
        # 单纯等进程退出不等于停服。先固定本次已停安装的真实 data，持有到发表结束。
        mode_update = scoped is not None and scoped['bundle'] == bundle and scoped['stopped_prefix'] == prefix
        pinned = None
        if mode_update:
            from agent_py_agent.agent.common.nofollow_fs import open_verified_nofollow_directory

            try:
                pinned = open_verified_nofollow_directory((prefix / "data").resolve())
            except FileNotFoundError:
                pass  # 初装在建好标记但未建 data 时中断，原初始化流程仍可重试。
            else:
                held.callback(os.close, pinned)
                if os.fstat(pinned).st_uid != os.geteuid():
                    raise ValueError("更新未收紧旧权限：data 不属于当前账户。")
        initialize_data(prefix, target, manifest.get("python_layout"))
        adoption_receipt = reconcile_runtime_db_generations_for_install(
            prefix,
            version=manifest["version"],
            previous_release=previous_release,
            candidate_release=candidate_release,
        )
        record = json.loads(marker.read_text(encoding="utf-8"))
        state_path = prefix / ADOPTION_RECEIPT_FILENAME
        try:
            if mode_update and _current_release_has_data_modes(prefix):
                print("旧数据的权限上一版已收紧，这次不用再走全部文件", flush=True)
            elif mode_update:
                # 原接管盘点先按自身协议记录缺口；改模式是新版本发表前的准备，失败沿原激活/恢复义务处理。
                from agent_py_agent.agent.common.offline_data_modes import (
                    tighten_offline_data_modes,
                )

                changed, skipped = tighten_offline_data_modes(prefix, pinned_root=pinned)
                coverage = "；类型或身份未核实的条目也计入跳过，未展开目录只计目录本身" if skipped else ""
                print(f"已收紧 {changed} 个同组/他人可写的数据文件和文件夹（未改内容）；"
                      f"跳过 {skipped} 个（链接/多链接/非本人）{coverage}", flush=True)
            (prefix / "bin").mkdir(exist_ok=True)
            launcher = prefix / "bin" / "my-agent-preview"
            temporary = launcher.with_name(f".launcher-{os.getpid()}")
            try:
                temporary.write_text(launcher_text(prefix), encoding="utf-8")
                temporary.chmod(0o755)
                os.replace(temporary, launcher)
            finally:
                temporary.unlink(missing_ok=True)
            alias = prefix / "bin" / "my-agent"
            if not (alias.is_symlink() and os.readlink(alias) == "my-agent-preview"):
                # 旧安装留下的文件副本、指向旧版本或悬空的链接会让 Supervisor 继续拉起旧发行；同目录临时链接原子替换。
                temporary_alias = alias.with_name(f".alias-{os.getpid()}")
                temporary_alias.unlink(missing_ok=True)
                try:
                    temporary_alias.symlink_to("my-agent-preview")
                    os.replace(temporary_alias, alias)
                finally:
                    temporary_alias.unlink(missing_ok=True)
            current = prefix / f".current-{os.getpid()}"
            current.unlink(missing_ok=True)
            try:
                current.symlink_to(Path("releases") / manifest["version"])
                if (pids := active_processes(prefix)) and (busy := _busy_installation_error(prefix, pids, final=True)):
                    raise busy
                if pinned is not None and not os.path.samestat((prefix / "data").stat(), os.fstat(pinned)):
                    raise ValueError("更新未切换：原数据目录已变化。")
                os.replace(current, prefix / "current")
            finally:
                current.unlink(missing_ok=True)
            adoption_receipt = verify_and_settle_release_activation(
                state_path,
                current_link_path=prefix / "current",
                candidate_release=candidate_release,
                release_version=manifest["version"],
            )
        except BaseException as exc:
            try:
                record_activation_publication_failure(
                    state_path,
                    error=exc,
                    current_link_path=prefix / "current",
                )
            except Exception:
                pass
            raise
        # 激活成功后才交付一次摘要。若配置已写但上次切换失败，重试仍须告知；期间手动关闭则不误报。
        reuse = record.get("config_migrations", {}).get(_HTTP_REUSE_MIGRATION)
        summary = {}
        if (isinstance(reuse, dict) and reuse.get("phase") == "completed"
                and reuse.get("new_value") == 64 and "reported_at" not in reuse):
            from agent_py_agent.agent.settings.config_io import load_simple_yaml

            if load_simple_yaml(prefix / "data/config/agent_config.yaml").get(_HTTP_REUSE_KEY) == 64:
                summary["config_upgrade_summary"] = (
                    "主模型 HTTP 连接复用已开启，每条线路最多保留 64 条空闲连接。"
                    "如需关闭，在 data/config/agent_config.yaml 中设置 model_http_max_idle_connections: 0。"
                )
            reuse["reported_at"] = time.time()
            _atomic_write_config(marker, json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    return {"version": manifest["version"], **record, **summary, "runtime_db_generation_adoption": adoption_receipt}


# LLM: CLI 是唯一安装入口；仅打印原 gateway start 与 TUI 命令，不在安装时启动后台或联网。
# 函数用途: 执行离线安装并打印启动、模型配置与更新命令。
# LLM: 实例发现只认同 uid 的原安装标记，不递归扫描业务目录；自定义安装从环境/PATH 定位，多实例不猜。
# 函数用途: 查找当前用户已有离线安装，自动更新原 prefix，输入错目录时明确拒绝第二套实例。
def discover_installations(roots=None) -> list[Path]:
    roots = list(roots) if roots is not None else [Path('/app'), Path('/opt'), Path.home()]
    candidates = []
    configured = os.environ.get('MY_AGENT_HOME')
    if configured:
        candidates.append(Path(configured).expanduser().parent)
    for name in ('my-agent', 'my-agent-preview'):
        if executable := shutil.which(name):
            candidates.append(Path(executable).resolve().parent.parent)
    for root in roots:
        if not root.is_dir():
            continue
        candidates.append(root)
        candidates.extend(path for path in root.iterdir() if path.is_dir() and not path.is_symlink())
    found = set()
    for path in candidates:
        marker = path / MARKER
        if not marker.is_file() or marker.is_symlink():
            continue
        try:
            row = json.loads(marker.read_text(encoding='utf-8'))
            resolved = path.resolve()
            if row.get('schema') == SCHEMA and row.get('owner_uid') == os.getuid() and row.get('prefix') == str(resolved) and path.stat().st_uid == os.getuid():
                found.add(resolved)
        except (OSError, ValueError):
            continue
    return sorted(found)


# LLM: 自动更新唯一原实例；显式不同路径也不能意外建第二套，多实例时必须选择已登记 prefix。
# 函数用途: 决定首装或更新的准确目录，目录检查失败时还未停服务或写磁盘。
def resolve_install_prefix(requested: Path | None, *, roots=None) -> Path:
    found = discover_installations(roots)
    selected = requested.expanduser().resolve() if requested is not None else None
    if selected is not None:
        # 显式更新深层自定义 prefix 仍核对同一标记合同，不能因未列在浅层发现根中误当成第二套安装。
        found = sorted(set(found) | set(discover_installations([selected])))
        if found and selected not in found:
            raise ValueError('发现已有安装：' + ', '.join(str(path) for path in found) + '；请更新原目录，不能自动建立第二个 Gateway')
        return selected
    if len(found)>1:
        raise ValueError('发现多个安装，请用 --prefix 精确选择：' + ', '.join(str(path) for path in found))
    return found[0] if found else Path('/app/.my-agent')


# LLM: 仅复用原owner/runtime解析器，安装器环境不覆盖持久prefix；不创建第二套服务目录。
# 函数用途: 找到准确安装的Gateway服务路径，供维护锁、原服务与Supervisor共用。
def _update_service_paths(prefix):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.settings import load_config
    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.agent.user_space.home_root import configured_home_root
    from agent_py_agent.agent.user_space.owner_resolver import (
        home_paths_with_owner,
        owner_identity_from_config,
        resolve_owner_home,
    )
    from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent

    config = load_config(prefix / 'data' / 'config' / 'agent_config.yaml')
    base = home_paths(configured_home_root(config, env={'MY_AGENT_HOME': str(prefix / 'data')}))
    owner = resolve_owner_home(base.root, owner_identity_from_config(config))
    scoped = home_paths_with_owner(base, owner)
    return gateway_paths_from_root(runtime_paths_for_agent(config, owner.home_dir, scoped)['gateway_workspace'])


def _update_service_record(path):
    """复用私有文件快照。只读本人单链接记录；缺失、不可读、不是本人是三种不同情形。"""
    from agent_py_agent.agent.common.nofollow_fs import read_bytes_snapshot_beneath

    snap = read_bytes_snapshot_beneath(path.parent, (path.name,), max_bytes=4 << 20, require_dir_fd=True)
    if snap is None:
        return {}, None
    info = snap.stat
    parent = path.parent.lstat()
    if (snap.parents != ((parent.st_dev, parent.st_ino),) or parent.st_uid != os.getuid()
            or info.st_uid != os.getuid() or info.st_mode & 0o022
            or not 0 < info.st_mtime_ns <= time.time_ns()):
        raise ValueError('服务记录属主、权限或写入时间无法核实')
    record = json.loads(snap.content)
    if not isinstance(record, dict):
        raise ValueError('服务记录不是 JSON 对象')
    return record, (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, snap.parents, snap.changed_ns)


# LLM: 只读原PID记录及内核生存事实，复用原身份检查，不从状态文案猜活进程。
# 函数用途: 确认更新前某个准确服务是否在运行。
def _service_alive(path):
    from agent_py_agent.agent.common.process_identity import linux_process_exited
    from agent_py_agent.agent.gateway_parts import is_pid_alive
    from agent_py_agent.agent.gateway_parts.daemon_control import get_running_pid

    pid = get_running_pid(path)
    return bool(pid and is_pid_alive(pid) and (not sys.platform.startswith('linux') or not linux_process_exited(pid)))



class _ServiceRegistration(NamedTuple):
    identity: dict
    stamp: tuple
    kernel: tuple


def _verified_update_service(prefix, path, snapshot=None):
    from agent_py_agent.agent.gateway_parts.daemon_metadata import (
        complete_process_identity,
        process_identity_is_live,
    )

    try:
        record, stamp = _update_service_record(path) if snapshot is None else snapshot
        identity = complete_process_identity(record)
        if (identity is None or type(identity['start_time']) is not int
                or identity['host_id'] != identity['host_id'].strip()):
            return None
        pid = identity['pid']
        if not 1 < pid <= 2**31 - 1 or pid in (os.getpid(), os.getppid()):
            return None
        # 1208 的适配器和网关共用 PID 写入器，故适配器还必须有相同出生代次的角色记录。
        if path.name == 'supervisor.pid':
            if record.get('kind') != 'my-agent-supervisor':
                return None
        elif record.get('kind') != 'my-agent-gateway':
            return None
        elif path.name == 'adapter.pid':
            state, _ = _update_service_record(path.with_name('adapter_state.json'))
            if (state.get('kind') != 'my-agent-adapter' or type(state.get('pid')) is not int or state['pid'] != pid
                    or type(state.get('start_time')) is not int or state['start_time'] != identity['start_time']
                    or state.get('host_id', identity['host_id']) != identity['host_id']):
                return None
        elif path.name == 'gateway.pid':
            argv = record.get('argv')
            if not isinstance(argv, list) or ('gateway', 'run') not in zip(argv, argv[1:], strict=False):
                return None
        else:
            return None
        prefix = prefix.resolve()
        executable = (prefix / 'current/runtime/bin/python3').resolve(strict=True)
        if not executable.is_relative_to(prefix / 'releases'):
            return None
        kernel = _process_identity(pid)
        if (kernel != (os.getuid(), str(executable), str(identity['start_time']), 0)
                or process_identity_is_live(identity) is not True
                or not _belongs_to_installation(prefix, pid, _process_argv(pid), _process_parent_tty(pid))):
            return None
        return _ServiceRegistration(identity, stamp, kernel)
    except (OSError, ValueError, OverflowError, RuntimeError):
        return None


def _close_update_pidfd(descriptor):
    with suppress(OSError):
        os.close(descriptor)


def _bind_update_service(stack, prefix, path, registration=None):
    """在 systemd 或旧 CLI 可能移除登记之前，固定原服务的一代，句柄始终不换。"""
    registration = registration or _verified_update_service(prefix, path)
    if registration is None:
        return None
    try:
        descriptor = _open_pidfd(registration.identity['pid'])
        stack.callback(_close_update_pidfd, descriptor)
        poll = select.poll()
        poll.register(descriptor, select.POLLIN)
        if _verified_update_service(prefix, path) == registration:
            return registration, descriptor, poll
    except (AttributeError, OSError, ValueError, OverflowError):
        return None
    return None


def _bound_service_exited(binding, wait_ms):
    # Linux 线程组退出（含待收尸）才可读。PID 文件消失、进程不可查、无效句柄都不是退出证明。
    _, descriptor, poll = binding
    events = poll.poll(wait_ms)
    if not events:
        return False
    if (len(events) != 1 or events[0][0] != descriptor
            or events[0][1] not in (select.POLLIN, select.POLLIN | select.POLLHUP)):
        raise ValueError('原进程退出状态不可读')
    return True


def _stop_bound_service(prefix, path, binding):
    registration, descriptor, _ = binding
    try:
        if _bound_service_exited(binding, 0):
            return True
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if _verified_update_service(prefix, path) != registration:
                return _bound_service_exited(binding, 0)
            try:
                _send_pidfd_signal(descriptor, sig)
            except ProcessLookupError:
                return _bound_service_exited(binding, 0)
            if _bound_service_exited(binding, 10_000):
                return True
    except (OSError, ValueError, OverflowError):
        return False
    return False


def _boot_ticks():
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME) * os.sysconf('SC_CLK_TCK') // 10**9


def _watchdog_start_window(root):
    # CLI 的另一种退出码 2 是已登记 unit 启动失败，不能被迟到的进程掩盖。
    if root is None or sys.platform != 'linux':
        return None
    try:
        for name in ('supervisor_service.json', 'supervisor.pid'):
            try:
                (root / name).lstat()
                return None
            except FileNotFoundError:
                pass
        parent = root.lstat()
        return time.time_ns(), _boot_ticks(), ((parent.st_dev, parent.st_ino),)
    except (AttributeError, OSError, ValueError):
        return None


def _confirm_new_watchdog(prefix, root, window):
    try:
        end_tick = _boot_ticks()
        deadline = time.monotonic() + 20
        while time.monotonic() <= deadline:
            try:
                (root / 'supervisor_service.json').lstat()
                return False
            except FileNotFoundError:
                pass
            with ExitStack() as stack:
                binding = _bind_update_service(stack, prefix, root / 'supervisor.pid')
                if binding is not None:
                    registration, _, poll = binding
                    return (time.monotonic() <= deadline and registration.stamp[2] >= window[0]
                            and registration.stamp[4] == window[2]
                            and not poll.poll(0)
                            and window[1] < registration.identity['start_time'] <= end_tick)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.2, remaining))
        return False
    except (AttributeError, OSError, ValueError):
        return False


# LLM: 维护锁原子发表，固定schema/TTL；恢复先撤锁，不把服务启动失败伪装成成功或永久维护。
# 函数用途: 让守望进程在离线更新期间暂停，恢复时忽略原锁已不存在。
def _maintenance_lock(root, *, remove=False):
    target = root / 'maintenance_lock.json'
    if remove:
        target.unlink(missing_ok=True)
        return
    root.mkdir(parents=True, exist_ok=True)
    now = time.time()
    payload = {'schema': 'my-agent.maintenance-lock.v1', 'reason': 'offline_update', 'actor': 'installer',
        'created_at': now, 'expires_at': now + 1800, 'pid': os.getpid()}
    temporary = root / f'.maintenance-lock-{os.getpid()}.tmp'
    try:
        temporary.write_text(json.dumps(payload) + '\n', encoding='utf-8')
        temporary.chmod(0o600)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


# 需要先停、更新后再拉起的 user unit 状态；activating 含 Restart=always 的自动重启等待窗口（RestartSec 内），
# 不停就会在更新途中再拉起一个旧 Supervisor。
_SUPERVISOR_UNIT_RUNNING_STATES = frozenset({'active', 'reloading', 'activating'})


# LLM: systemd单元名仅来自对象元数据或固定默认，写锁/停服务前拒绝坏类型；无systemctl不尝试用户服务。
#   is-active 退出码 0 即 active/reloading（原判定不变）；另按输出的状态名把自动重启等待中（activating）也算活动，
#   必须先停，更新后再按原状态拉起。
# 函数用途: 读取Supervisor安装单元名，并查询本用户单元是否活动。
def _supervisor_unit_state(root):
    unit = _supervisor_unit_name(root)
    active = False
    if shutil.which('systemctl') is not None:
        result = subprocess.run(['systemctl', '--user', 'is-active', unit], timeout=30, check=False,
                                capture_output=True, text=True)
        active = result.returncode == 0 or (result.stdout or '').strip() in _SUPERVISOR_UNIT_RUNNING_STATES
    return active, unit


# 函数用途: 从本安装的 Supervisor 服务回执读取 unit 名（缺回执取固定默认），坏类型或非法名称在停服务前拒绝。
def _supervisor_unit_name(root):
    record = root / 'supervisor_service.json'
    unit = _update_json_object(record).get('unit_name', 'my-agent-gw-supervisor.service') if record.exists() else 'my-agent-gw-supervisor.service'
    if not isinstance(unit, str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.@:-]*\.service', unit):
        raise ValueError('Supervisor systemd单元名无效')
    return unit


# LLM: 只读诊断：报告 unit 主进程实际运行的发行目录名，供停服务前与 current 对比（不一致说明旧 Supervisor 正在拉起旧发行）；
#   无 systemctl、无 /proc、主进程为 0 或不属于本安装时返回 None，不影响更新流程。
# 函数用途: 返回 Supervisor unit 主进程所在的发行版本目录名。
def _supervisor_unit_release(prefix: Path, unit: str, *, proc_root: Path = Path('/proc')) -> str | None:
    if shutil.which('systemctl') is None:
        return None
    result = subprocess.run(['systemctl', '--user', 'show', '-p', 'MainPID', '--value', unit], timeout=30,
                            check=False, capture_output=True, text=True)
    pid = result.stdout.strip()
    if result.returncode or not pid.isdigit() or int(pid) == 0:
        return None
    try:
        executable = (proc_root / pid / 'exe').resolve(strict=True)
    except OSError:
        return None
    releases = (prefix / 'releases').resolve()
    return executable.relative_to(releases).parts[0] if executable.is_relative_to(releases) else None


# LLM: 更新控制只接受JSON对象，不将数组/标量变成默认状态；在任何服务停止前校验。
# 函数用途: 读取发行协议和Supervisor控制元数据，坏记录明确拒绝。
def _update_json_object(path):
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError('更新元数据必须是JSON对象：' + str(path))
    return value


# LLM: 仅控制已确认属于原Supervisor的用户单元，任何停启失败都阻止把升级称为成功。
# 函数用途: 沿systemctl暂停或恢复更新前已运行的守望服务。
def _control_supervisor_unit(action, unit):
    result = subprocess.run(['systemctl', '--user', action, unit], timeout=60, check=False)
    if result.returncode:
        raise ValueError('Supervisor用户服务控制未完成：' + action + ' ' + unit)


# 函数用途: 返回本人 Supervisor user unit 文件及按文件名排序的 drop-in 片段（systemd 合并顺序）。
def _supervisor_unit_files(unit: str) -> tuple[Path, list[Path]]:
    base = Path.home() / ".config" / "systemd" / "user" / unit
    drop = base.with_name(unit + ".d")
    drop_ins = sorted(path for path in drop.glob("*.conf") if path.is_file()) if drop.is_dir() else []
    return base, drop_ins


# LLM: 逐文件按出现顺序取 ExecStart，空值即重置（drop-in 常见 ExecStart= 后再写整行）；只认 [Service] 段，不解释其它字段。
# 函数用途: 返回合并后有效 ExecStart 的 (来源文件, 行号, 原始值)，没有时返回 None。
def _effective_exec_start(files: list[Path]) -> tuple[Path, int, str] | None:
    effective = None
    for path in files:
        section = ""
        for index, line in enumerate(path.read_text(encoding="utf-8").splitlines()):
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                section = stripped
            elif section == "[Service]" and stripped.startswith("ExecStart="):
                value = stripped[len("ExecStart="):].strip()
                effective = (path, index, value) if value else None
    return effective


# 函数用途: 把 ExecStart 值拆成参数列表（去掉 systemd 前缀符号，%% 还原为 %）；无法解析时返回空列表。
def _exec_start_argv(value: str) -> list[str]:
    try:
        return [part.replace("%%", "%") for part in shlex.split(value.lstrip("@-:+!"))]
    except ValueError:
        return []


# LLM: --update 时核对 Supervisor user unit：有效 ExecStart 钉在本安装 releases/<版本> 下的解释器（旧回退形态
#   <prefix>/releases/…/python3 -m agent_py_agent <参数>）时，systemd 会反复拉起与 current 不匹配的旧发行，改为
#   <prefix>/bin/my-agent <参数>（稳定启动器跟随 current，参数原样保留）。只认钉在本安装 releases 下的路径：指向其它安装
#   或其它程序的 unit 不是本安装的，原样不动。只修主 unit 那一行；运维 drop-in（override.conf 附加参数）从不改写，
#   drop-in 自己钉死本安装旧版本时在停任何服务前拒绝更新。只读，不写盘。
# 函数用途: 生成 Supervisor unit 的修复计划；无需修复时 unit_after 为 None。
def plan_supervisor_unit_reconcile(prefix: Path, unit: str) -> dict:
    base, drop_ins = _supervisor_unit_files(unit)
    plan = {"unit": unit, "unit_path": base, "unit_before": None, "unit_after": None}
    if not base.is_file():
        return plan
    effective = _effective_exec_start([base, *drop_ins])
    argv = _exec_start_argv(effective[2]) if effective is not None else []
    releases = prefix / "releases"
    if not argv or not (Path(argv[0]).is_relative_to(releases)
                        or Path(argv[0]).resolve().is_relative_to(releases.resolve())):
        return plan
    path, index, _value = effective
    if path != base:
        raise ValueError(f"Supervisor 用户服务 {path} 的 ExecStart 钉在本安装旧发行 {argv[0]}，旧版本会被反复拉起；"
                         f"请改为稳定启动器 {prefix / 'bin' / 'my-agent'}（保留附加参数）后再更新")
    module = argv.index("agent_py_agent", 1) if "agent_py_agent" in argv[1:] else 0
    if module and argv[module - 1] == "-m":
        arguments = argv[module + 1:]
    elif Path(argv[0]).name.startswith("python"):
        raise ValueError(f"Supervisor 用户服务 {path} 的 ExecStart 形态无法识别（{argv[0]} 未以 -m agent_py_agent 启动）；"
                         f"请改为稳定启动器 {prefix / 'bin' / 'my-agent'} 后再更新")
    else:
        arguments = argv[1:]
    from agent_py_agent.cli.supervisor import supervisor_exec_start_line

    original = base.read_bytes()
    lines = original.decode("utf-8").splitlines(keepends=True)
    ending = "\n" if lines[index].endswith("\n") else ""
    lines[index] = supervisor_exec_start_line([str(prefix / "bin" / "my-agent"), *arguments]) + ending
    plan.update(unit_before=original, unit_after="".join(lines).encode("utf-8"))
    return plan


# 函数用途: 执行一次本人 systemd 管理器重载；没有 systemctl 时跳过（unit 文件下次加载即生效）。
def _systemd_user_daemon_reload() -> None:
    if shutil.which("systemctl") is None:
        return
    result = subprocess.run(["systemctl", "--user", "daemon-reload"], timeout=60, check=False)
    if result.returncode:
        raise ValueError("Supervisor用户服务配置重载未完成：daemon-reload")


# LLM: 已停服务后、切换 current 前写入：修好的 unit 指向稳定启动器，切换成功或失败都与 current 一致；同目录临时文件原子替换
#   并 daemon-reload，随后由原恢复流程 start。restore=True 时把原字节写回并重载（失败回滚恢复更新前状态），重复写回无副作用。
# 函数用途: 应用或回滚 Supervisor unit 修复计划；无需修复时什么也不做。
def apply_supervisor_unit_reconcile(plan: dict, *, restore: bool = False) -> None:
    if plan["unit_after"] is None:
        return
    path = plan["unit_path"]
    temporary = path.with_name(f".{path.name}.reconcile-{os.getpid()}")
    try:
        temporary.write_bytes(plan["unit_before"] if restore else plan["unit_after"])
        temporary.chmod(stat.S_IMODE(path.stat().st_mode))
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    _systemd_user_daemon_reload()


# LLM: 新版本运行时拒绝共享 Skill 根下的链接条目与多硬链接 SKILL.md（SKILL_PATH_ESCAPE），旧版本照常加载。切换前只读列出
#   这些条目提醒运维改成真实目录：不阻断更新、不改写文件；扫描复用运行时同一有界扫描（路径数、深度上限），根不可读如实列出。
# 函数用途: 返回已装实例共享 Skill 根下会被新版本拒绝的链接条目（路径、代码、说明）。
def skill_link_preflight(prefix: Path) -> list[dict]:
    from agent_py_agent.agent.capability.builtin_seed import _scan_tree
    from agent_py_agent.agent.settings import load_config
    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.agent.user_space.home_root import configured_home_root

    config = load_config(prefix / 'data' / 'config' / 'agent_config.yaml')
    paths = home_paths(configured_home_root(config, env={'MY_AGENT_HOME': str(prefix / 'data')}))
    found = []
    for root in (paths.shared_skills_dir, paths.shared_optional_skills_dir):
        notes = []
        try:
            skill_dirs, _files = _scan_tree(root, "shared", notes)
        except OSError as error:
            found.append({"path": str(root), "code": "SKILL_READ_FAILED", "message": type(error).__name__})
            continue
        found.extend(note for note in notes if note["code"] == "SKILL_PATH_ESCAPE")
        for directory in skill_dirs:
            skill_md = directory / "SKILL.md"
            try:
                linked = skill_md.lstat().st_nlink > 1
            except OSError as error:
                found.append({"path": str(skill_md), "code": "SKILL_READ_FAILED", "message": type(error).__name__})
                continue
            if linked:
                found.append({"path": str(skill_md), "code": "SKILL_PATH_ESCAPE", "message": "hard-linked SKILL.md"})
    return found


# LLM: 恢复/启动动作失败仍硬拒绝，失败文案沿原前缀追加等待说明与退出码；停服务改走下方有界停止。
# 函数用途: 串行执行准确安装启动器的服务动作，不使用shell或按名字杀进程。
def _run_update_commands(prefix, commands, *, root=None):
    launcher = str(prefix / 'bin' / 'my-agent-preview')
    for arguments in commands:
        waiting = _update_step_waiting(arguments)
        print(f"离线更新步骤：{' '.join(arguments[:2])}（{waiting}）", flush=True)
        window = _watchdog_start_window(root) if arguments[:2] == ['gateway', 'supervisor-start'] else None
        result = subprocess.run([launcher, *arguments], timeout=6000, check=False)
        if result.returncode == 2 and window is not None and _confirm_new_watchdog(prefix, root, window):
            continue
        if result.returncode:
            hint = f"；可用 {launcher} gateway status 确认是否仍在冷启动" if arguments[:2] == ['gateway', 'start'] else ''
            raise ValueError('原实例服务控制未完成：' + ' '.join(arguments[:2])
                             + f"（{waiting}；退出码 {result.returncode}{hint}）")


class _StopSlot(NamedTuple):
    pid: int
    birth: str | None
    host: str | None


class _ConfirmedStop(NamedTuple):
    role: str
    pid: int
    command: list[str]
    detail: str


def _observe_update_record(path):
    # 这里只取可读的原记录。失效、不可读及不支持的平台不授予兜底权限，也不阻止旧命令。
    try:
        return _update_service_record(path)
    except (OSError, ValueError, OverflowError, RuntimeError):
        return {}, None


def _observed_stop_slot(snapshot):
    record, stamp = snapshot
    pid, birth, host = (record.get(key) for key in ('pid', 'start_time', 'host_id'))
    if stamp is None or type(pid) not in (int, str):
        return None
    try:
        pid = int(pid)
    except ValueError:
        return None
    if not 1 < pid <= 2**31 - 1:
        return None
    return _StopSlot(pid, str(birth) if type(birth) in (int, str) else None, host if type(host) is str else None)


def _protected_service(prefix, path, slots=None):
    # 旧命令自己也会发信号。登记仍指向本发行解释器时，必须核对当前程序和终端。
    if sys.platform != 'linux':
        return False
    slot = slots.get(path) if slots is not None else _observed_stop_slot(_observe_update_record(path))
    return bool(slot and (kernel := _process_identity(slot.pid)) and Path(kernel[1]).is_relative_to(prefix / 'releases')
                and (kernel[3] or not _belongs_to_installation(prefix, slot.pid, _process_argv(slot.pid), _process_parent_tty(slot.pid))))


def _observe_update_stops(handles, prefix, paths):
    slots, bindings = {}, {}
    if sys.platform == 'linux':
        for path in (paths.pid, paths.adapter_pid, paths.root / 'supervisor.pid'):
            snapshot = _observe_update_record(path)
            slots[path] = _observed_stop_slot(snapshot)
            registration = _verified_update_service(prefix, path, snapshot)
            if registration is not None and (binding := _bind_update_service(handles, prefix, path, registration)):
                bindings[path.stem] = (path, binding)
    return slots, bindings


def _reused_update_pids(prefix, targets):
    # 仅排除，不把服务登记提供给独立遗留发现当目标。安装切换的后续独立沉降不消费这个上下文。
    scope = _UPDATE_ORPHAN_OBSERVATIONS.get()
    if not targets or scope is None or scope[0] != prefix:
        return set()
    _, slots, exited = scope
    excluded = set(exited)
    for path, old in slots.items():
        current = _observed_stop_slot(_observe_update_record(path))
        if current is not None and current != old:
            excluded.add(current.pid)
        if (old is not None and old.birth is not None and (candidate := targets.get(old.pid)) is not None
                and old.birth != candidate[2]):
            excluded.add(old.pid)
    return targets.keys() & excluded


# LLM: 12-25 实测：磁盘被写满带宽时旧适配器卡在内核里约 35 秒不退。此时还没换版本，原服务会恢复，重来一次就行。
def _update_stop_error(command, detail):
    return ValueError('原实例服务控制未完成：' + ' '.join(command) + f"（{detail}；遗留进程清理后仍在运行）。"
                      '版本没有更换，数据没有改动；等机器不忙时再执行一次同样的命令')


# LLM: 旧 CLI 和历史补等/诊断仍是主路径；只在固定原代 pidfd 且旧 CLI 失败后用该句柄接手。
# 函数用途: 串行执行离线更新停止命令；保存旧失败说明和已经用句柄确认的原服务。
def _run_update_stop_commands(prefix, root, commands, bindings):
    launcher = str(prefix / 'bin' / 'my-agent-preview')
    failures, confirmed = [], []
    for arguments in commands:
        command = arguments[:2]
        supervisor = command == ['gateway', 'supervisor-stop']
        role = 'supervisor' if supervisor else arguments[0]
        if _protected_service(prefix, root / f'{role}.pid'):
            continue
        waiting = _update_step_waiting(arguments)
        print(f"离线更新步骤：{' '.join(command)}（{waiting}）", flush=True)
        try:
            code = subprocess.run([launcher, *arguments], timeout=_UPDATE_STOP_COMMAND_TIMEOUT_SECONDS,
                                  check=False).returncode
        except subprocess.TimeoutExpired:
            code = None
        if code == 0:
            continue
        adapter = command == ['adapter', 'stop']
        target = bindings.get(role)
        if supervisor:
            print('Supervisor停止命令未成功，继续原服务停止与遗留进程核验（旧发行可能不支持该命令）')
        if target is None and (supervisor or (adapter and _wait_legacy_adapter_exited(prefix))):
            continue
        outcome = f"{_UPDATE_STOP_COMMAND_TIMEOUT_SECONDS} 秒未返回" if code is None else f"退出码 {code}"
        if command == ['gateway', 'stop']:
            outcome += _update_blocking_sessions(prefix)
        detail = f"{waiting}；{outcome}"
        if target is not None:
            path, binding = target
            try:
                already_exited = _bound_service_exited(binding, 2000 if adapter else 0)
            except (OSError, ValueError, OverflowError) as error:
                raise _update_stop_error(command, detail) from error
            if not already_exited and not _stop_bound_service(prefix, path, binding):
                raise _update_stop_error(command, detail)
            confirmed.append(_ConfirmedStop(role, binding[0].identity['pid'], command, detail))
            if supervisor or (adapter and already_exited):
                continue
        failures.append((command, detail))
    return failures, confirmed


# LLM: 仅在 gateway stop 失败后只读列出本安装各 owner（本地 TUI 主用户与飞书等渠道用户/群）登记表里仍非终态的托管后台会话；
#   登记表地址沿 process_session_store_root 单一口径，读取沿 gateway stop 同一列表入口；不发信号、不写记录，读取异常只折成说明，
#   不掩盖原停止失败。
# 函数用途: 生成停止失败摘要里的阻塞后台会话明细（session_id、状态、记录路径），没有时返回空串。
def _update_blocking_sessions(prefix):
    try:
        from agent_py_agent.agent.gateway_parts.background_resource_report import (
            list_running_background_processes,
        )
        from agent_py_agent.agent.settings import load_config
        from agent_py_agent.agent.tooling.process_session_store import (
            ProcessSessionStore,
            process_session_store_root,
        )
        from agent_py_agent.agent.user_space.home_layout import home_paths
        from agent_py_agent.agent.user_space.home_root import configured_home_root

        config = load_config(prefix / 'data' / 'config' / 'agent_config.yaml')
        owners = home_paths(configured_home_root(config, env={'MY_AGENT_HOME': str(prefix / 'data')})).owners_dir
        homes = [path for pattern in ('local/*', 'providers/*/users/*', 'providers/*/groups/*')
                 for path in sorted(owners.glob(pattern)) if not path.name.startswith('.') and path.is_dir()]
        rows, unreadable = [], 0
        for root in dict.fromkeys(process_session_store_root(home, home) for home in homes):
            if not root.is_dir():
                continue
            running, errors = list_running_background_processes(root)
            unreadable += len(errors)
            store = ProcessSessionStore(root)
            rows.extend(f"{facts['session_id']}（状态 {facts['status']}，记录 {store.record_path(facts['session_id'])}）"
                        for facts in running)
    except Exception as error:  # noqa: BLE001 - 诊断失败不能替换原停止失败
        return f"；后台会话登记未能读取（{type(error).__name__}）"
    summary = f"；仍未结束的后台会话 {len(rows)} 个：" + "、".join(rows) if rows else ""
    return summary + (f"；另有 {unreadable} 条后台会话记录读取失败" if unreadable else "")


# LLM: 只在遗留进程清理之后按原PID记录与内核存活判定；仅已确认退出的服务删陈旧PID/停止请求（共用的Gateway停止请求
#   须Gateway与Supervisor都已退出），失败/超时的停止命令只有目标服务仍存活才沿原前缀拒绝，从而触发原回滚。
# 函数用途: 收尾快速停服务：清掉已退出服务的陈旧记录，旧CLI假失败但进程已退时提示并放行。
def _finish_update_stop(paths, failures, confirmed):
    supervisor_pid = paths.root / 'supervisor.pid'
    alive = {'gateway': _service_alive(paths.pid), 'adapter': _service_alive(paths.adapter_pid),
             'supervisor': _service_alive(supervisor_pid)}
    stale = {'gateway': (paths.pid,), 'adapter': (paths.adapter_pid, paths.root / 'adapter_stop.request'),
             'supervisor': (supervisor_pid,)}
    if not alive['gateway'] and not alive['supervisor']:
        stale['gateway'] += (paths.stop_request,)
    for service, files in stale.items():
        if not alive[service]:
            for path in files:
                path.unlink(missing_ok=True)
    for stopped in confirmed:
        if alive[stopped.role]:
            raise _update_stop_error(stopped.command, stopped.detail)
    for command, detail in failures:
        if alive[command[0]]:
            raise _update_stop_error(command, detail)
        print(f"旧版停止命令未正常完成（{' '.join(command)}：{detail}），已确认原进程已退出，继续离线更新", flush=True)


# LLM: 只按本次命令自带的等待参数说明在等什么、等多久，不另设超时；失败文案沿原前缀追加同一说明与退出码。
# 函数用途: 生成离线更新某一步的等待说明。
def _update_step_waiting(arguments):
    if '--ready-timeout' in arguments[:-1]:
        return f"等待 Gateway HTTP 就绪，超时 {arguments[arguments.index('--ready-timeout') + 1]} 秒"
    if '--background-timeout' in arguments[:-1]:
        return f"等待请求排空并停止后台任务，后台超时 {arguments[arguments.index('--background-timeout') + 1]} 秒"
    if '--timeout' in arguments[:-1] and '--kill' in arguments:
        return f"等待 Gateway 正常退出，超时 {arguments[arguments.index('--timeout') + 1]} 秒后强制结束"
    return "等待命令完成"


# LLM: 旧发行adapter stop发SIGTERM后仅等5秒，此处补等最多2秒，仅在原adapter_pid确实退出后清理遗留文件并放行。
# 函数用途: 兼容旧版CLI停止超时过短导致的飞书通道收尾假失败。
def _wait_legacy_adapter_exited(prefix: Path, timeout: float = 2.0) -> bool:
    paths = _update_service_paths(prefix)
    deadline = time.monotonic() + max(0.1, float(timeout))
    while time.monotonic() < deadline:
        if not _service_alive(paths.adapter_pid):
            paths.adapter_pid.unlink(missing_ok=True)
            (paths.root / 'adapter_stop.request').unlink(missing_ok=True)
            return True
        time.sleep(0.2)
    return not _service_alive(paths.adapter_pid)


# --update 已成功切换后由 main 传给 update_services(restore=...) 的恢复请求：元组内容仍是更新前服务状态（三/六元组不变），
# 类型表示再确保 Gateway、已配置飞书与本安装已启用的 Supervisor 在线；失败回滚只传普通元组，从不扩大启动范围。
class CompletedUpdateRestore(tuple):
    pass


# LLM: 复用投递注册表的“已配置”判定（feishu_app_id/secret 经 SecretRef 解析后非空），配置沿本安装原路径读取；不联网、不打印凭据。
# 函数用途: 判断本安装是否已配置飞书通道，供--update成功后自动后台启动适配器。
def _feishu_configured(prefix: Path) -> bool:
    from agent_py_agent.agent.delivery.registry import _configured_secret_fields
    from agent_py_agent.agent.settings import load_config

    config = load_config(prefix / 'data' / 'config' / 'agent_config.yaml')
    return _configured_secret_fields(config, ('feishu_app_id', 'feishu_app_secret'))


# LLM: 仅本人systemctl存在、unit名来自本安装回执或固定默认、合并后有效ExecStart指向本prefix且is-enabled为enabled时才认作本安装
#   已装守望；只读，任一不满足返回None，不启动其它安装或运维已停用的unit。
# 函数用途: 找出--update成功后应确保在线的本安装Supervisor用户服务名。
def _installed_supervisor_unit(prefix: Path, root: Path) -> str | None:
    if shutil.which('systemctl') is None:
        return None
    unit = _supervisor_unit_name(root)
    base, drop_ins = _supervisor_unit_files(unit)
    effective = _effective_exec_start([base, *drop_ins]) if base.is_file() else None
    argv = _exec_start_argv(effective[2]) if effective is not None else []
    if not argv or not Path(argv[0]).resolve().is_relative_to(prefix.resolve()):
        return None
    result = subprocess.run(['systemctl', '--user', 'is-enabled', unit], timeout=30, check=False,
                            capture_output=True, text=True)
    return unit if (result.stdout or '').strip() in ('enabled', 'enabled-runtime') else None


# LLM: 独立尝试每个原活跃组件，收集错误后一起报；准确维护根由停止调用栈或当前原路径解析传入。
#   CompletedUpdateRestore（仅--update成功）另确保Gateway、已配置飞书（--daemon后台）与本安装已启用Supervisor在线，并打印一行启动摘要。
# 函数用途: 先撤维护锁再恢复原连接和守望，一个组件失败不丢掉其它恢复义务。
def _restore_update_services(prefix, root, original):
    _maintenance_lock(root, remove=True)
    gateway, adapter, channel = original[:3]
    supervisor_alive, unit_active, unit = original[3:] if len(original) > 3 else (False, False, None)
    completed = isinstance(original, CompletedUpdateRestore)
    errors = []
    if completed:
        gateway = True
        try:
            if not adapter and _feishu_configured(prefix):
                adapter, channel = True, 'feishu'
        except (OSError, ValueError) as error:
            errors.append(f'飞书配置未确认，未自动启动适配器：{error}')
        try:
            if not (unit_active or supervisor_alive) and (installed := _installed_supervisor_unit(prefix, root)):
                unit_active, unit = True, installed
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            errors.append(f'Supervisor用户服务状态未确认：{error}')
    ready_timeout = str(_UPDATE_START_READY_SECONDS)
    operations = ([('cli', ['gateway', 'start', '--ready-timeout', ready_timeout], 'Gateway')] if gateway else []) + (
        [('cli', ['adapter', 'start', '--daemon', '--channel', channel], f'{channel} 通道适配器（--daemon）')]
        if adapter else [])
    if unit_active:
        operations.append(('systemd', unit, f'Supervisor 用户服务 {unit}'))
    elif supervisor_alive:
        operations.append(('cli', ['gateway', 'supervisor-start'], 'Supervisor'))
    if completed:
        print('从用散文件存数据的旧版升上来时，第一次启动要先把大家的旧文件接进数据库：一般一两分钟，'
              '数据多、盘又慢的机器最多十几分钟，下面会显示进度，请等它完成', flush=True)
    started = []
    for kind, value, label in operations:
        try:
            role = 'supervisor' if kind == 'systemd' or value[1] == 'supervisor-start' else value[0]
            if _protected_service(prefix, root / f'{role}.pid'):
                continue
            if kind == 'systemd':
                _control_supervisor_unit('start', value)
            else:
                _run_update_commands(prefix, [value], root=root)
            started.append(label)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            errors.append(str(error))
    if completed:
        print('离线更新完成，已在后台启动：' + ('、'.join(started) or '无'), flush=True)
    if errors:
        raise ValueError('原实例服务恢复未完成：' + '；'.join(errors))
    return original


# LLM: 原三元组兼容；Supervisor活跃才扩展六元组，配置先验、锁先于stop；任意中断沿原已捕获root恢复，不重解析权限。
#   停服务走快速有界命令（gateway stop --timeout 3 --kill，兼容旧发行），旧CLI失败/超时也先做遗留进程清理再按PID存活定夺。
# 函数用途: 暂停本安装守望与服务，清理遗留进程；失败仍撤维护锁并尝试所有原恢复义务。
def update_services(prefix: Path, *, restore: tuple | None = None) -> tuple:
    paths = _update_service_paths(prefix)
    if restore is not None:
        return _restore_update_services(prefix, paths.root, restore)
    with ExitStack() as handles:
        slots, bindings = _observe_update_stops(handles, prefix, paths)
        return _stop_update_services(prefix, paths, slots, bindings)


def _stop_update_services(prefix, paths, slots, bindings):
    adapter_alive = _service_alive(paths.adapter_pid) and not _protected_service(prefix, paths.adapter_pid, slots)
    channel = restore_channel(json.loads((paths.root / 'adapter_state.json').read_text(encoding='utf-8'))) if adapter_alive else 'all'
    original = (_service_alive(paths.pid) and not _protected_service(prefix, paths.pid, slots), adapter_alive, channel)
    supervisor_alive = _service_alive(paths.root / 'supervisor.pid')
    unit_active, unit = _supervisor_unit_state(paths.root)
    if _protected_service(prefix, paths.root / 'supervisor.pid', slots):
        supervisor_alive = unit_active = False
    release = _update_json_object(prefix / 'current' / 'release.json')
    protocols = release.get('protocols')
    if protocols is None:
        protocols = {}
    if not isinstance(protocols, dict):
        raise ValueError('发行包protocols必须是JSON对象')
    if supervisor_alive or unit_active:
        original = (*original, supervisor_alive, unit_active, unit)
    _maintenance_lock(paths.root)
    try:
        if unit_active and not _protected_service(prefix, paths.root / 'supervisor.pid'):
            _control_supervisor_unit('stop', unit)
        commands = ([['gateway', 'supervisor-stop']] if supervisor_alive else []) + (
            [['adapter', 'stop']] if adapter_alive else []) + [['gateway', 'stop', '--timeout', '3', '--kill']]
        failures, confirmed = _run_update_stop_commands(prefix, paths.root, commands, bindings)
        if slots:
            token = _UPDATE_ORPHAN_OBSERVATIONS.set((prefix.resolve(), slots, tuple(stop.pid for stop in confirmed)))
            try:
                cleanup_orphan_background_processes(prefix)
            finally:
                _UPDATE_ORPHAN_OBSERVATIONS.reset(token)
        else:
            cleanup_orphan_background_processes(prefix)
        _finish_update_stop(paths, failures, confirmed)
    except BaseException as error:
        try:
            _restore_update_services(prefix, paths.root, original)
        except (OSError, ValueError, subprocess.SubprocessError) as restore_error:
            raise ValueError(f'更新停止未完成：{error}；恢复亦未完成：{restore_error}') from error
        raise
    return original


# LLM: 旧发行的周期状态没有 requested_channel，显式从原 registry channels 快照迁移；非法/冲突记录在停服务前拒绝。
# 函数用途: 从结构化启动参数或已注册通道确定恢复范围，不读取命令行正文、不把未知通道猜成 all。
def restore_channel(state: dict) -> str:
    if not isinstance(state, dict):
        raise ValueError('原适配器通道记录不可用，未停止服务')
    rows = state.get('channels')
    names = [row.get('name') for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    if not names or len(names) != len(rows) or any(not isinstance(name, str) or name not in {'feishu'} for name in names) or len(names) != len(set(names)):
        raise ValueError('原适配器通道记录不可用，未停止服务')
    requested = state.get('requested_channel')
    if requested is not None:
        if not isinstance(requested, str) or requested not in {'feishu', 'all'} or (requested != 'all' and set(names) != {requested}):
            raise ValueError('原适配器通道记录冲突，未停止服务')
        return requested
    return names[0] if len(names) == 1 else 'all'


def _linux_bwrap_preflight(prefix: Path) -> str | None:
    """Run a non-blocking Linux userns probe and warn cleanly if restricted."""
    if not sys.platform.startswith("linux"):
        return None
    lib = prefix / "current" / "runtime" / "lib"
    candidates = [lib / name / "site-packages/agent_py_agent/vendor/bin/bwrap.linux-x86_64" for name in ("python3.14", "python3.14t")]
    if lib.is_dir():
        candidates.extend(sorted(lib.glob("python3.*/site-packages/agent_py_agent/vendor/bin/bwrap.linux-x86_64"), reverse=True))
    bwrap = next((str(path) for path in candidates if path.is_file()), None) or shutil.which("bwrap")
    if not bwrap:
        return None
    try:
        proc = subprocess.run([bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--unshare-user", "--", "true"], capture_output=True, text=True, timeout=3, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"警告：bwrap userns 预检未通过（{error}）；Ubuntu 24.04+ 请检查 kernel.apparmor_restrict_unprivileged_userns。"
    if proc.returncode != 0:
        raw_detail = (proc.stderr or "").strip() or (proc.stdout or "").strip() or f"exit={proc.returncode}"
        detail = raw_detail.splitlines()[0][:160]
        return f"警告：bwrap --unshare-user 预检失败（{detail}）；Ubuntu 24.04+ 请检查 kernel.apparmor_restrict_unprivileged_userns。"
    return None


# LLM: 只读提示，不安装、不启用任何服务；守望状态读不出时按没有启用提示，不把已完成的安装改判失败。
# 函数用途: 本安装没有启用守望服务时，说明网关崩溃或重启后不会自己启动，并给出要执行的命令。
def _unattended_gateway_notice(prefix: Path, command: str) -> str | None:
    try:
        if _installed_supervisor_unit(prefix, _update_service_paths(prefix).root) is not None:
            return None
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"守望服务状态没有读到：{error}")
    if shutil.which("systemctl") is None:
        return ("注意：这台机器没有 systemd，网关崩溃或机器重启后不会自己启动，"
                f"需要手动执行：{command} gateway start --ready-timeout 30\n"
                f"执行 {command} gateway supervisor start 后，网关崩溃会自动重启；机器重启后这条命令要再执行一次。")
    account = shlex.quote(getpass.getuser())
    return ("注意：守望服务还没有启用，网关崩溃或机器重启后不会自己启动。需要自动启动时，用运行网关的账号执行这两条命令：\n"
            f"loginctl enable-linger {account}\n{command} gateway supervisor install-service")


# LLM: 安装切换沿原服务排空；主失败与恢复失败必须同时报告，中断亦尝试原恢复，不将超时/未知签成功。
#   失败回滚只恢复更新前在运行的组件；仅--update成功才确保Gateway、已配置飞书与本安装已启用Supervisor在线。
# 函数用途: 校验并更新原实例，恢复原连接；保留安装首因且不掩盖恢复欠账。
def main() -> int:
    parser = argparse.ArgumentParser(description="my-agent 临时离线安装 / 更新")
    parser.add_argument("--prefix", type=Path, help="省略时识别原实例并更新；首装默认 /app/.my-agent")
    parser.add_argument("--update", action="store_true", help="退出 TUI 后自动停止原实例后台并在更新后恢复原连接")
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    bundle = Path(__file__).resolve().parent
    try:
        if args.verify_only:
            print(json.dumps({"verified": verify(bundle)["version"]}, ensure_ascii=False))
            return 0
        prefix = resolve_install_prefix(args.prefix)
        manifest = verify(bundle)
        services = None
        unit_plan = None
        prior_current_dir = _current_release_dir(prefix)
        try:
            if (prefix / MARKER).is_file():
                assert_interactive_processes_exited(prefix)
                for entry in skill_link_preflight(prefix):
                    print(f"警告：新版本将拒绝链接形式的 Skill 条目 {entry['path']}（{entry['code']}：{entry['message']}）；"
                          "请改为真实目录或普通文件", flush=True)
                unit = _supervisor_unit_name(_update_service_paths(prefix).root)
                plan = plan_supervisor_unit_reconcile(prefix, unit)
                running = _supervisor_unit_release(prefix, unit) if plan["unit_path"].is_file() else None
                current = (prefix / 'current').resolve().name
                if running is not None and running != current:
                    print(f"警告：Supervisor 用户服务 {unit} 正在运行发行 {running}，与 current（{current}）不一致；"
                          "更新会先停止它，再按稳定启动器重启", flush=True)
                services = update_services(prefix)
                unit_plan = plan
                apply_supervisor_unit_reconcile(unit_plan)
            # 停服务后不再重复全量哈希bundle，缩短停服务到锁内活动进程检查的窗口；停过服务才在锁内有界沉降。
            result = _install_from_main(bundle, prefix, manifest, settle_background_on_update=services is not None)
        except BaseException as error:
            if _adoption_blocks_old_resume(prefix, error):
                if not isinstance(error, Exception):
                    print("安装被中断：运行库已进入新代际或半采用状态，已阻止不兼容旧版本恢复服务。", file=sys.stderr)
                    raise
                raise ValueError(
                    f"安装未完成（运行库代际接管已提交或处于半采用状态，已阻止不兼容旧版本恢复服务；"
                    f"请保持停写，修复阻断后用原路径和同一新包重试；不能继续时，按离线指南恢复升级前停写快照）：{error}"
                ) from error
            restore_errors = []
            if unit_plan is not None and _current_release_dir(prefix) == prior_current_dir:
                try:
                    apply_supervisor_unit_reconcile(unit_plan, restore=True)
                except (OSError, ValueError, subprocess.SubprocessError) as restore_error:
                    restore_errors.append(str(restore_error))
            if services is not None:
                try:
                    update_services(prefix, restore=services)
                except (OSError, ValueError, subprocess.SubprocessError) as restore_error:
                    restore_errors.append(str(restore_error))
            if restore_errors:
                raise ValueError(f'安装未完成：{error}；服务恢复亦未完成：{"；".join(restore_errors)}') from error
            raise
        else:
            if services is not None:
                update_services(prefix, restore=CompletedUpdateRestore(services) if args.update else services)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"安装失败：{error}", file=sys.stderr)
        return 1
    command = shlex.quote(str(Path(result["prefix"]) / "bin" / "my-agent-preview"))
    print(f"安装完成：{result['version']}\n程序及更新目录：{result['prefix']}\n数据目录：{result['data']}")
    if summary := result.get("config_upgrade_summary"):
        print(summary)
    print(f"首次配置模型：{command} --configure-model\n启动后台：{command} gateway start --ready-timeout 30\n进入 TUI：{command}")
    print(f"更新：退出 TUI 后，执行 {command} update --package 新包.run。退回旧版也用这个已安装的新版入口，不要直接运行旧包。")
    if warning := _linux_bwrap_preflight(Path(result["prefix"])):
        print(warning)
    if notice := _unattended_gateway_notice(Path(result["prefix"]), command):
        print(notice)
    return 0



# LLM: 仅本安装进程的tty决定交互阻断，cmdline只补诊断；不向交互进程发信号或输入退出键。
# 函数用途: 更新停服务前要求TUI退出，保留原PID错误前缀供旧调用方识别。
def assert_interactive_processes_exited(prefix):
    for row in inspect_active_processes(prefix):
        if row['interactive']:
            raise ValueError(f"请先退出本安装 TUI/交互进程再更新：PID {row['pid']} ({row['cmdline'] or 'unknown'})")

if __name__ == "__main__":
    raise SystemExit(main())
