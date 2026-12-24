# LLM: 子代理结构和代次变化共用原创建文件锁；只允许当前线程/进程重入同一 canonical 路径，旧侧车仍是权威，K0 仅保存可修复镜像。
# 模块用途: 为创建、换轮和控制的嵌套短事务提供同一把锁，模型调用和进程等待必须在锁外。
from __future__ import annotations

import hashlib
import itertools
import os
import stat
import threading
from collections import OrderedDict
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack, contextmanager
from pathlib import Path

from ..common import step_looks
from ..common.json_io import (
    fcntl,
    locked_json_path,
    shared_json_file_lock,
    write_private_json_file_atomic_unlocked,
)
from ..common.nofollow_fs import unlink_file_beneath
from ..common.owner_write_errors import SubagentCreationGuardBusy
from ..concurrency.creation_scope import (
    CreationExit as _CreationExit,
)
from ..concurrency.creation_scope import (
    defer_until_creation_guards_exit as defer_until_creation_guards_exit,
)
from ..concurrency.creation_scope import (
    held_guards as _HELD_GUARDS,
)
from ..concurrency.creation_scope import (
    holds_any_creation_guard as holds_any_creation_guard,
)
from ..concurrency.lock_order import LockLevel
from ..user_space import mirror_creation_root

# 本进程创建锁代次表最多保留的锁路径条数；超出时只淘汰没有活动引用、最久未用的条目。
_CREATION_GENERATION_MAX_ENTRIES = 1024
# A18：锁路径 -> [代次, 活动引用数]。代次取自进程内单调序列，只在持锁事务真实写入后推进；
#   条目被淘汰后重建只会拿到更大的新值，锁外准备绝不会因代次回绕而误判"期间没有提交"。
_CREATION_GENERATIONS: OrderedDict[str, list[int]] = OrderedDict()
_CREATION_GENERATIONS_LOCK = threading.Lock()
_CREATION_GENERATION_SEQUENCE = itertools.count(1)
_GUARD_PATHS: OrderedDict[str, tuple[str, Path]] = OrderedDict()
_MIRRORED_EMPTY_WORKSPACES: OrderedDict[str, tuple[str, str, str]] = OrderedDict()
_DEFAULT_OS_REALPATH = os.path.realpath


def _workspace_dir_tag(raw_path: str) -> str:
    try:
        info = os.lstat(raw_path)
    except OSError:
        return "missing"
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return "non_dir"
    return f"{info.st_dev}:{info.st_ino}:{info.st_mode}"


def _guard_file_tag(path: Path) -> str:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unreadable"
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return "irregular"
    return f"{info.st_dev}:{info.st_ino}:{info.st_mtime_ns}:{info.st_ctime_ns}:{info.st_mode}"


def _unadmitted_empty_mirror_signature(workspace: str | Path, project: Path) -> tuple[str, str, str] | None:
    ws = Path(os.path.abspath(workspace))
    if ws.name != "subagents" or ws.parts[-5:-2] != ("workspace", "runtime", "workspaces"):
        return None
    if project.parent != ws:
        return None
    if _guard_file_tag(ws.parents[4] / "owner_state.sqlite3") != "absent":
        return None
    sig = (
        _guard_file_tag(project),
        _guard_file_tag(project.with_name(project.name + ".lock")),
        _guard_file_tag(project.with_name(".creation-exclusive-generation.lock")),
    )
    if "unreadable" in sig or "irregular" in sig:
        return None
    return sig


def _guard_path(workspace: str | Path) -> Path:
    if os.name == "nt" or os.path.realpath is not _DEFAULT_OS_REALPATH:
        return (Path(workspace) / ".create-subagents.guard").resolve()
    # 收口一次要问七八遍同一把锁在哪；锁本身照旧每次真的去取。
    return step_looks.once(("creation guard", os.fspath(workspace)), lambda: _look_up_guard_path(os.fspath(workspace)))


def _look_up_guard_path(raw_key: str) -> Path:
    tag = _workspace_dir_tag(raw_key)
    if tag not in ("missing", "non_dir"):
        with _CREATION_GENERATIONS_LOCK:
            cached = _GUARD_PATHS.get(raw_key)
            if cached is not None and cached[0] == tag:
                _GUARD_PATHS.move_to_end(raw_key)
                return cached[1]
    resolved = (Path(raw_key) / ".create-subagents.guard").resolve()
    if tag not in ("missing", "non_dir") and _workspace_dir_tag(str(resolved.parent)) == tag:
        with _CREATION_GENERATIONS_LOCK:
            _GUARD_PATHS[raw_key] = (tag, resolved)
            _GUARD_PATHS.move_to_end(raw_key)
            while len(_GUARD_PATHS) > _CREATION_GENERATION_MAX_ENTRIES:
                _GUARD_PATHS.popitem(last=False)
    return resolved


def _root_guard_path_at(project: Path, root_id: str) -> Path:
    digest = hashlib.sha256(root_id.encode("utf-8")).hexdigest()
    return project.parent / ".creation-roots" / digest[:2] / digest


def _root_guard_path(workspace: str | Path, root_id: str) -> Path:
    return _root_guard_path_at(_guard_path(workspace), root_id)


def _active_creation_root_at(project: Path) -> str:
    return _HELD_GUARDS.roots.get((os.getpid(), str(project)), "")


def active_creation_root(workspace: str | Path) -> str:
    return _active_creation_root_at(_guard_path(workspace))


def _creation_guard_held_at(project: Path) -> bool:
    return (os.getpid(), str(project)) in _HELD_GUARDS.paths


# LLM: 只读线程本地重入表，不取锁、不创建文件；用于热读判断“已在收口短事务里”，从而可在锁内点修而不新等锁。
# 函数用途: 判断当前线程是否已持某工作区的子代理创建锁。
def creation_guard_held(workspace: str | Path) -> bool:
    return _creation_guard_held_at(_guard_path(workspace))


@contextmanager
def _creation_guard_exit_scope():
    current = _HELD_GUARDS.exit_scope
    pid = os.getpid()
    if current is not None and current.pid == pid:
        yield
        return
    scope = _CreationExit(pid)
    _HELD_GUARDS.exit_scope = scope
    failure = None
    try:
        yield
    except BaseException as exc:
        failure = exc
        raise
    finally:
        del _HELD_GUARDS.exit_scope
        primary = failure
        for callback in itertools.chain(scope.witnesses.values(), scope.callbacks):
            try:
                callback(primary)
            except Exception as exc:
                if primary is None:
                    primary = exc
                else:
                    primary.add_note(f"子代理创建锁退出收尾失败（{type(exc).__name__}）")
        if failure is None and primary is not None:
            raise primary


# LLM: 调用方持 _CREATION_GENERATIONS_LOCK。缺失条目以新序列值建立；超界时按最久未用顺序只淘汰引用数为 0 的条目，
#   正被持锁事务或锁外准备引用的条目原样保留（上界只会被这些活动引用暂时撑高）。
# 函数用途: 取得并刷新一条创建代次表条目，同时维持表的条数上界。
def _generation_entry_locked(key: str) -> list[int]:
    entry = _CREATION_GENERATIONS.get(key)
    if entry is None:
        entry = _CREATION_GENERATIONS[key] = [next(_CREATION_GENERATION_SEQUENCE), 0]
    _CREATION_GENERATIONS.move_to_end(key)
    excess = len(_CREATION_GENERATIONS) - _CREATION_GENERATION_MAX_ENTRIES
    if excess > 0:
        idle = [name for name, (_, refs) in _CREATION_GENERATIONS.items() if refs == 0 and name != key]
        for name in idle[:excess]:
            del _CREATION_GENERATIONS[name]
    return entry


# 函数用途: 给创建代次条目加一个活动引用，期间不会被淘汰。
def _pin_generation(key: str) -> None:
    with _CREATION_GENERATIONS_LOCK:
        _generation_entry_locked(key)[1] += 1


# 函数用途: 归还一个活动引用；引用归零后条目才可被淘汰。
def _unpin_generation(key: str) -> None:
    with _CREATION_GENERATIONS_LOCK:
        entry = _CREATION_GENERATIONS.get(key)
        if entry is not None and entry[1] > 0:
            entry[1] -= 1


def _mirror_creation_root(
    workspace: str | Path, project: Path, root: Path | None, anchor: str, *,
    mutation: bool = False, acquired: bool = False, creator: tuple[str, str, bool] | None = None,
) -> None:
    scope = _HELD_GUARDS.exit_scope
    witnesses = scope.witnesses if scope is not None and scope.pid == os.getpid() else None
    mirror_creation_root(workspace, project, root, anchor, mutation=mutation, acquired=acquired,
                         creator=creator, missing_witnesses=witnesses)


# LLM: 代次 = 本进程代次值 + 逻辑代次锚点文件 (ino, mtime_ns, ctime_ns)；任一进程的持锁事务真实写入后退出前都原子替换
#   逻辑锚点（绝不替换活跃 .lock），跨进程在 POSIX 与 Windows 上均可观测。只 stat，不创建文件；缺失记 None（尚无提交）。
# 函数用途: 读取工作区子代理创建事务的当前代次。
def creation_generation(workspace: str | Path, *, root_id: str = "") -> tuple:
    project = _guard_path(workspace)
    path = _root_guard_path_at(project, root_id) if root_id else project
    _mirror_creation_root(workspace, project, path if root_id else None, root_id)
    with _CREATION_GENERATIONS_LOCK:
        local = _generation_entry_locked(str(path))[0]
    stamp = _guard_stamp(path)
    if not root_id:
        return (local, stamp)
    return (local, stamp, _guard_stamp(project.with_name(".creation-exclusive-generation.lock")))


def _guard_stamp(path: Path) -> tuple | None:
    try:
        info = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_ctime_ns


# LLM: 锁外准备从记代次到锁内 CAS 全程钉住该条目（活动引用），表满时淘汰只落在别的空闲条目上，身份不丢。
# 函数用途: 钉住工作区创建代次条目，并给出准备开始前的代次。
@contextmanager
def pinned_creation_generation(workspace: str | Path, *, root_id: str = ""):
    project = _guard_path(workspace)
    key = str(_root_guard_path_at(project, root_id) if root_id else project)
    _pin_generation(key)
    try:
        yield creation_generation(workspace, root_id=root_id)
    finally:
        _unpin_generation(key)


# LLM: 只标记持锁事务：本线程正持该工作区创建锁时记“已真实写入”，退出锁时才推进代次。锁外写者（心跳等）
#   本来就不与锁内准备串行、不在 CAS 覆盖范围内，不推进；只读或无改动的事务（如无事可收的父回合收口）也不推进。
# 函数用途: 记录当前创建锁事务对子代理状态做了真实提交。
def note_creation_commit(workspace: str | Path) -> None:
    held = _HELD_GUARDS.paths
    if not held:
        return
    project = _guard_path(workspace)
    root_id = _active_creation_root_at(project)
    path = _root_guard_path_at(project, root_id) if root_id else project
    key = (os.getpid(), str(path))
    if key in held:
        _HELD_GUARDS.dirty.add(key)


# LLM: 仍持锁时调用：先在互斥锁内推进本进程单调代次并立即释放互斥锁，再通过私有原子替换发布逻辑代次锚点给其他进程看；
#   绝不替换或删除活跃 .lock 文件，不调用非便携的 nofollow utime，真实 I/O 异常原样传播。
# 函数用途: 宣告一次真实提交的创建锁事务已结束，使在此之前的锁外准备在提交时走重新准备。
def _bump_creation_generation(path: Path) -> None:
    with _CREATION_GENERATIONS_LOCK:
        _generation_entry_locked(str(path))[0] = next(_CREATION_GENERATION_SEQUENCE)
        _MIRRORED_EMPTY_WORKSPACES.pop(str(path), None)
    write_private_json_file_atomic_unlocked(path, {})


# 函数用途: 外层取得创建锁后登记重入并钉住该路径的代次条目。
def _enter_guard(key: tuple, held: set) -> None:
    held.add(key)
    _pin_generation(key[1])


# LLM: 仍持文件锁时调用；本事务有真实写入才推进代次，然后解钉。
# 函数用途: 外层退出创建锁前撤销重入登记并按需推进代次。
def _exit_guard(key: tuple, held: set, path: Path) -> bool:
    held.remove(key)
    dirty = _HELD_GUARDS.dirty
    committed = key in dirty
    if committed:
        dirty.discard(key)
    try:
        if committed:
            _bump_creation_generation(path)
    finally:
        _unpin_generation(key[1])
    return committed


# 同一进程和线程可重入；非阻塞调用只转换取锁竞争，事务内的业务异常原样传播。
@contextmanager
def subagent_creation_guard(workspace: str | Path, *, blocking: bool = True, _empty_observation=None):
    path = _guard_path(workspace)
    key = (os.getpid(), str(path))
    held = _HELD_GUARDS.paths
    if key in held:
        yield
        return
    if _active_creation_root_at(path):
        raise RuntimeError("根级子代理创建锁禁止升级为项目排他锁")

    with _creation_guard_exit_scope(), ExitStack() as stack:
        if not blocking:
            try:
                stack.enter_context(locked_json_path(path, blocking=False, category=LockLevel.CG))
            except BlockingIOError as error:
                raise SubagentCreationGuardBusy(str(path)) from error
        else:
            stack.enter_context(locked_json_path(path, category=LockLevel.CG))
        anchor, observed = "", None
        if _empty_observation is not None:
            anchor, unused = _empty_observation
            observed = _root_guard_path_at(path, anchor)
            if _root_sidecars_present(observed) or not unused():
                # Optional observation only. Release this try-lock before the caller takes
                # the ordinary root guard; a rejected probe must not write another K7 head.
                yield False
                return
        _enter_guard(key, held)
        try:
            # For an empty-root closeout observe the actual absence under this same exclusive
            # barrier. K7 still derives both heads from files in one operation; it grants nothing.
            skip_mirror = False
            empty_sig = _unadmitted_empty_mirror_signature(workspace, path) if _empty_observation is not None else None
            if empty_sig is not None:
                with _CREATION_GENERATIONS_LOCK:
                    if _MIRRORED_EMPTY_WORKSPACES.get(key[1]) == empty_sig:
                        _MIRRORED_EMPTY_WORKSPACES.move_to_end(key[1])
                        skip_mirror = True
            if not skip_mirror:
                _mirror_creation_root(workspace, path, observed, anchor, acquired=True)
                if empty_sig is not None:
                    with _CREATION_GENERATIONS_LOCK:
                        _MIRRORED_EMPTY_WORKSPACES[key[1]] = empty_sig
                        _MIRRORED_EMPTY_WORKSPACES.move_to_end(key[1])
                        while len(_MIRRORED_EMPTY_WORKSPACES) > _CREATION_GENERATION_MAX_ENTRIES:
                            _MIRRORED_EMPTY_WORKSPACES.popitem(last=False)
            yield True if _empty_observation is not None else None
        finally:
            if _exit_guard(key, held, path):
                with _CREATION_GENERATIONS_LOCK:
                    _MIRRORED_EMPTY_WORKSPACES.pop(key[1], None)
                write_private_json_file_atomic_unlocked(path.with_name(".creation-exclusive-generation.lock"), {})
                _mirror_creation_root(workspace, path, None, "", mutation=True)


@contextmanager
def subagent_root_creation_guard(workspace: str | Path, root_id: str, *, blocking: bool = True):
    """共享项目屏障，排他持有同一业务根；原全局写者与所有根互斥。"""
    workspace_path = _guard_path(workspace)
    if not root_id or _creation_guard_held_at(workspace_path):
        with subagent_creation_guard(workspace, blocking=blocking):
            yield
        return
    current_root = _active_creation_root_at(workspace_path)
    if current_root:
        if current_root != root_id:
            raise RuntimeError("不允许在一个子代理创建事务中持有两个业务根")
        yield
        return
    root_path = _root_guard_path_at(workspace_path, root_id)
    workspace_key = (os.getpid(), str(workspace_path))
    root_key = (os.getpid(), str(root_path))
    held = _HELD_GUARDS.paths
    roots = _HELD_GUARDS.roots
    with _creation_guard_exit_scope(), ExitStack() as stack:
        try:
            stack.enter_context(shared_json_file_lock(workspace_path, category=LockLevel.CG_BARRIER, blocking=blocking))
            stack.enter_context(locked_json_path(root_path, category=LockLevel.CG, blocking=blocking))
        except BlockingIOError as error:
            raise SubagentCreationGuardBusy(str(root_path)) from error
        _enter_guard(root_key, held)
        roots[workspace_key] = root_id
        try:
            _mirror_creation_root(workspace, workspace_path, root_path, root_id, acquired=True)
            yield
        finally:
            del roots[workspace_key]
            if _exit_guard(root_key, held, root_path):
                # _exit_guard 已原子发布 root_path 逻辑代次锚点；这里再发布聚合工作区代次锚点，
                # 不触碰 .creation-exclusive-generation.lock，避免无关根被连带失效。
                _bump_creation_generation(workspace_path)
                _mirror_creation_root(workspace, workspace_path, root_path, root_id, mutation=True)


def bind_creation_root_creator(workspace: str | Path, root_id: str, run_id: str, parent_id: str, *,
                               confirmed: bool = False) -> None:
    """Attach the actual prepared identity while the original root guard pins its reservation."""
    if root_id:
        project = _guard_path(workspace)
        if _active_creation_root_at(project) == root_id:
            _mirror_creation_root(workspace, project, _root_guard_path_at(project, root_id),
                                  root_id, creator=(run_id, parent_id, confirmed), mutation=True)


def _root_sidecars_present(path: Path) -> bool:
    return _guard_stamp(path) is not None or _guard_stamp(path.with_suffix(".lock")) is not None


@contextmanager
def empty_closeout_barrier(workspace: str | Path, root_id: str, *, unused: Callable[[], bool]):
    """Opportunistically provide the real workspace writer guard for a no-child observation.

    Every root writer and waiter holds this file shared, or already holds it exclusive.
    Never wait for it, delete a lock, advance a generation, or treat a missing TaskLink as
    authority. The caller enters its ordinary root guard inside this scope on *all* paths.
    """
    if fcntl is not None and root_id:
        project = _guard_path(workspace)
        if not _creation_guard_held_at(project) and not _active_creation_root_at(project):
            root = _root_guard_path_at(project, root_id)
            # A hint only. Recheck under the stronger, nonblocking guard; never replace an
            # existing root transaction with a workspace transaction, including a bare reservation.
            with ExitStack() as locks:
                suitable = False
                try:
                    if not _root_sidecars_present(root):
                        suitable = locks.enter_context(subagent_creation_guard(
                            workspace, blocking=False, _empty_observation=(root_id, unused)))
                # absent: 锁忙或读不到只说明这条捷径走不了，下面照旧进原来的根锁
                except OSError:
                    pass  # Busy/unreadable means try the original guard. Errors from the body are not caught.
                if suitable:
                    yield
                    return
    yield


def creation_root_sidecars_exist(workspace: str | Path, root_id: str) -> bool:
    project = _guard_path(workspace)
    path = _root_guard_path_at(project, root_id)
    _mirror_creation_root(workspace, project, path, root_id)
    return _root_sidecars_present(path)


def retire_subagent_creation_root(workspace: str | Path, root_id: str, *, verified_inactive: Callable[[], AbstractContextManager[bool]]) -> bool:
    """在项目排他屏障内复核关闭证明，退役一个没有运行引用或等待者的业务根锁。"""
    if not root_id or active_creation_root(workspace):
        return False
    project = _guard_path(workspace)
    stamp = _root_guard_path(workspace, root_id)
    lock = stamp.with_suffix(".lock")
    # 没有待收侧车便不取锁，不创建目录。进屏障后仍需重新读文件与领域证明。
    if not creation_root_sidecars_exist(workspace, root_id):
        return False
    try:
        with subagent_creation_guard(workspace, blocking=False):
            if not creation_root_sidecars_exist(workspace, root_id):
                return False
            with verified_inactive() as inactive:
                if inactive is not True:
                    return False
                # 旧进程也在根 CAS 中比较该代次。先推进再删除，避免锁外准备把
                # "未建立 → 其他进程发表 → 退役" 误认为从未发表。等待根锁的线程
                # 也持项目共享屏障，取到排他后没有任何等待者能继续使用旧 inode。
                write_private_json_file_atomic_unlocked(project.with_name(".creation-exclusive-generation.lock"), {})
                unlink_file_beneath(project.parent, stamp.relative_to(project.parent).parts)
                unlink_file_beneath(project.parent, lock.relative_to(project.parent).parts)
                _mirror_creation_root(workspace, project, stamp, root_id, mutation=True)
                return True
    except SubagentCreationGuardBusy:
        return False


# LLM: owner 预留回收专用：锁序 owner 预留→根创建锁，只尝试一次、绝不等待；拿到才可在锁内核实“从未发表”。
#   本线程已持同一锁（外层事务重入）一律按没拿到处理：外层可能正在发表，不能据此回收。
# 函数用途: 非阻塞尝试子代理创建锁，产出是否真正取得独占。
@contextmanager
def try_subagent_creation_guard(workspace: str | Path):
    path = _guard_path(workspace)
    key = (os.getpid(), str(path))
    held = _HELD_GUARDS.paths
    if key in held:
        yield False
        return

    with _creation_guard_exit_scope(), ExitStack() as stack:
        try:
            stack.enter_context(locked_json_path(path, blocking=False, category=LockLevel.CG))
        except BlockingIOError:
            acquired = False
        else:
            acquired = True
            _enter_guard(key, held)
        try:
            if acquired:
                _mirror_creation_root(workspace, path, None, "", acquired=True)
            yield acquired
        finally:
            if acquired and _exit_guard(key, held, path):
                _mirror_creation_root(workspace, path, None, "", mutation=True)
