"""子代理 owner 级整批容量预留：跨项目统计活跃孩子，在根创建锁之前用 owner 短事务原子预留整批名额。"""

# LLM: 60-TUI 2.2/L40：子代理目录按项目工作区哈希分开，原容量只数本项目索引，owner 上限 50 时两个项目可各收 50。
#   账本放在 owner 工作区的宿主服务子树（workspace/runtime/services，配额外），各项目 manager 解析到同一路径；
#   owner 锁只包“回收过期预留→登记本项目→统计→整批写入或整批拒绝”这段短事务，锁序固定为 owner 预留→根创建锁，
#   已持根创建锁或 M/L 时 owner 锁只尝试一次。已发表的孩子由各项目索引计数，预留只占“尚未在索引出现”的名额；
#   崩溃留下的预留须租期已过、且在其根创建锁内核实从未发表才回收，已发表的 run 名额永不释放。
# 模块用途: 提供 owner 级子代理整批预留、在锁核验、幂等释放与无锁占用快照。
from __future__ import annotations

import json
import os
import stat
import time
import uuid
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from ....common.json_io import (
    locked_json_path,
    write_private_json_file_atomic_unlocked,
)
from ....common.nofollow_fs import read_bytes_beneath
from ....common.opaque_id import validate_opaque_id
from ....common.runtime_gate_registry import current_thread_holds_runtime_gate
from ....concurrency.lock_order import LockLevel, held_locks
from ...coordination import holds_any_creation_guard, try_subagent_creation_guard
from .run_index import SubagentRunIndex, SubagentRunIndexUnavailable

# 整批预留的租期：过期后、且在其根创建锁内核实从未发表，才可被别的 owner 事务回收。
_OWNER_RESERVATION_LEASE_SECONDS = 300
# owner 预留短事务等待 owner 锁的上限；超时按账本忙碌拒绝，本批未启动。
_OWNER_CAPACITY_LOCK_WAIT_SECONDS = 5
# 一次统计最多读取的项目子代理索引数；超出按容量状态不可读拒绝，绝不把没数到的项目当零。
_OWNER_CAPACITY_WORKSPACE_MAX_COUNT = 256
_LEDGER_NAME = "ledger.json"
_OWNER_CAPACITY_MAX_LEDGER_BYTES = 2 * 1024 * 1024
_INDEX_NAME = ".run-index.sqlite3"
# 当前线程正在提交的本批预留；锁内重新准备时容量快照不把自己的预留再算一遍。
_BOUND_RESERVATION: ContextVar[str] = ContextVar("subagent_owner_reservation", default="")


class OwnerCapacityUnavailable(RuntimeError):
    """owner 级预留账本不可读、owner 锁忙或项目过多；不能当成零占用。"""


# 类用途: 一条已写入 owner 账本的整批预留，供锁内核验与释放引用。
@dataclass(frozen=True)
class OwnerCapacityReservation:
    reservation_id: str
    directory: Path
    workspace: str
    count: int
    expires_at: float


# 类用途: 一次 owner 短事务的裁决：是否整批预留，以及裁决时的 owner 级占用事实。
@dataclass(frozen=True)
class OwnerCapacityDecision:
    admitted: bool
    reservation: OwnerCapacityReservation | None
    # 本批之前的 owner 级占用：各项目已提交活跃数 + 尚未在索引出现的预留名额。
    owner_active: int
    # owner_active 中尚未发表的预留名额。
    reserved: int
    # 本事务按“租期已过且核实从未发表”回收的名额。
    reclaimed: int
    # 各 owner 级上限剩余量的最小值。
    available: int


# LLM: 无 owner home（本地非托管）时没有跨项目 owner 范围，返回 None 由调用方沿用原项目内容量。
# 函数用途: 返回 owner 级子代理容量账本目录。
def owner_capacity_dir(manager: object) -> Path | None:
    workspace = getattr(getattr(manager, "home_paths", manager), "owner_workspace_dir", None)
    if not isinstance(workspace, str | Path) or not str(workspace).strip():
        owner_home = getattr(manager, "owner_home_dir", "")
        if not isinstance(owner_home, str | Path) or not str(owner_home).strip():
            return None
        workspace = Path(owner_home) / "workspace"
    return Path(workspace) / "runtime" / "services" / "subagent_capacity"


def _workspace_key(workspace: str | Path) -> str:
    return str(Path(workspace).resolve())


# LLM: 账本由宿主原子替换写入；缺失即空账本，坏文件或字段不合规按不可读 fail closed，绝不当作没有预留。
# 函数用途: 读取并校验 owner 级预留账本。
def _read_ledger(directory: Path) -> dict:
    try:
        content = read_bytes_beneath(directory, (_LEDGER_NAME,), max_bytes=_OWNER_CAPACITY_MAX_LEDGER_BYTES)
    except FileNotFoundError:
        content = None
    except (OSError, ValueError) as exc:
        raise OwnerCapacityUnavailable(f"读取 owner 容量账本失败（{type(exc).__name__}）") from exc
    if content is None:
        return {"schema": 1, "workspaces": [], "reservations": {}}
    try:
        payload = json.loads(content)
    except (UnicodeError, ValueError) as exc:
        raise OwnerCapacityUnavailable(f"解析 owner 容量账本失败（{type(exc).__name__}）") from exc
    if not isinstance(payload, dict):
        raise OwnerCapacityUnavailable("owner 容量账本不是对象")
    workspaces, reservations = payload.get("workspaces"), payload.get("reservations")
    if (payload.get("schema") != 1 or not isinstance(workspaces, list) or not isinstance(reservations, dict)
            or not all(isinstance(item, str) and item for item in workspaces)):
        raise OwnerCapacityUnavailable(f"owner subagent capacity ledger is invalid: {directory / _LEDGER_NAME}")
    for row in reservations.values():
        if (not isinstance(row, dict) or not isinstance(row.get("workspace"), str)
                or type(row.get("count")) is not int or row["count"] < 0
                or type(row.get("expires_at")) not in (int, float) or not isinstance(row.get("run_ids"), list)):
            raise OwnerCapacityUnavailable(f"owner subagent capacity reservation is invalid: {directory / _LEDGER_NAME}")
        try:
            for run_id in row["run_ids"]:
                validate_opaque_id(run_id, kind="run_id")
        except ValueError as exc:
            raise OwnerCapacityUnavailable("owner subagent capacity reservation run id is invalid") from exc
    return {"schema": 1, "workspaces": list(workspaces), "reservations": dict(reservations)}


def registered_owner_creation_workspaces(home) -> tuple[Path, ...]:
    """只消费 owner 容量宿主已登记项目，不发现陌生目录或竞争额度锁。"""
    directory = owner_capacity_dir(home)
    if directory is None:
        return ()
    registered = _read_ledger(directory)["workspaces"]
    if len(registered) > _OWNER_CAPACITY_WORKSPACE_MAX_COUNT:
        raise OwnerCapacityUnavailable("已登记项目超过维护核验上限")
    return tuple(sorted({Path(path) for path in registered}))


# LLM: 已持根创建锁、M/L 或任何高于 owner 预留级别的锁时只尝试一次（锁序 owner 预留→根创建锁，绝不反向等待）；
#   否则在固定上限内等待。拿不到统一报忙碌，由调用方整批 not_started。
# 函数用途: 进入 owner 级预留短事务。
@contextmanager
def _owner_transaction(directory: Path):
    ledger = directory / _LEDGER_NAME
    try_only = (holds_any_creation_guard() or current_thread_holds_runtime_gate()
                or any(entry.level is not None and entry.level >= LockLevel.OWNER_CAPACITY for entry in held_locks()))
    with ExitStack() as stack:
        try:
            if try_only:
                stack.enter_context(locked_json_path(ledger, blocking=False, category=LockLevel.OWNER_CAPACITY))
            else:
                stack.enter_context(locked_json_path(
                    ledger, category=LockLevel.OWNER_CAPACITY,
                    deadline_s=time.monotonic() + _OWNER_CAPACITY_LOCK_WAIT_SECONDS))
        except BlockingIOError as error:
            raise OwnerCapacityUnavailable("owner subagent capacity ledger is busy") from error
        yield


def _index_exists(workspace: Path) -> bool:
    try:
        directory_info = os.lstat(workspace)
        if not stat.S_ISDIR(directory_info.st_mode):
            raise OwnerCapacityUnavailable("项目子代理目录不是普通目录")
        info = os.lstat(workspace / _INDEX_NAME)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise OwnerCapacityUnavailable("子代理索引不是普通文件")
    return True


def _run_index(manager: object, own: str, workspace: str):
    if workspace == own:
        return manager.persistence.run_index
    path = Path(workspace)
    if path.resolve() != path or not _index_exists(path):
        raise OwnerCapacityUnavailable("已登记项目缺少子代理索引，请先恢复索引")
    return SubagentRunIndex(path, read_only=True)


def _counted_workspaces(directory: Path, ledger: dict, own: str) -> list[str]:
    found = dict.fromkeys([own, *ledger["workspaces"]])
    try:
        with os.scandir(directory.parent.parent / "workspaces") as entries:
            for count, entry in enumerate(entries, 1):
                if count > _OWNER_CAPACITY_WORKSPACE_MAX_COUNT:
                    raise OwnerCapacityUnavailable("项目清单超过本次可核验范围")
                if entry.is_dir(follow_symlinks=False):
                    path = Path(entry.path) / "subagents"
                    if _index_exists(path):
                        found.setdefault(_workspace_key(path))
                    elif path.is_dir():
                        with os.scandir(path) as inventory:
                            if next(inventory, None) is not None:
                                raise OwnerCapacityUnavailable("存在无法核验的项目库存，请先完成运行索引迁移")
    except FileNotFoundError:
        pass
    if len(found) > _OWNER_CAPACITY_WORKSPACE_MAX_COUNT:
        raise OwnerCapacityUnavailable("项目清单超过本次可核验范围")
    return list(found)


def _owner_occupancy(manager, directory, ledger, own, *, exclude="", include_own=True):
    by_workspace = {}
    for reservation_id, row in ledger["reservations"].items():
        if reservation_id != exclude:
            by_workspace.setdefault(row["workspace"], []).append(row)
    active = reserved = 0
    workspaces = dict.fromkeys([*_counted_workspaces(directory, ledger, own), *by_workspace])
    for workspace in workspaces:
        rows = by_workspace.get(workspace, ())
        if workspace == own and not include_own and not rows:
            continue
        candidates = {run_id for row in rows for run_id in row["run_ids"]}
        # 同一 SQLite 快照：发表落在两次独立查询间会让活跃数与预留同时漏一名。
        workspace_active, known = _run_index(manager, own, workspace).owner_capacity_snapshot(candidates)
        if workspace != own or include_own:
            active += workspace_active
        reserved += sum(max(0, row["count"] - len(known.intersection(row["run_ids"]))) for row in rows)
    return active, reserved


def _unindexed_locators(workspace, run_ids, known):
    unresolved = []
    for run_id in run_ids:
        if run_id in known:
            continue
        try:
            os.lstat(workspace / run_id / "task.json")
        except FileNotFoundError:
            continue
        unresolved.append(run_id)
    return unresolved


def _reclaim_expired(manager: object, directory: Path, ledger: dict, own: str, now: float) -> int:
    freed = 0
    for reservation_id, row in list(ledger["reservations"].items()):
        run_ids = row["run_ids"]
        if row["expires_at"] > now or len(set(run_ids)) != row["count"]:
            continue
        workspace = Path(row["workspace"])
        if not workspace.is_dir():
            continue
        with try_subagent_creation_guard(workspace) as acquired:
            if not acquired:
                continue
            _, known = _run_index(manager, own, row["workspace"]).owner_capacity_snapshot(run_ids)
            unresolved = _unindexed_locators(workspace, run_ids, known)
            if row.get("published_pending_index") and len(known) != len(run_ids):
                continue
            del ledger["reservations"][reservation_id]
            freed += row["count"] - len(known) - len(unresolved)
            if unresolved:
                # 原预留 token 必须作废。仍待索引核实的发布使用独立条目继续占用名额。
                ledger["reservations"][uuid.uuid4().hex] = {
                    **row, "count": len(unresolved), "run_ids": unresolved, "published_pending_index": True,
                }
            # 保持原创建锁直到新账本可见，迟到创建者不会在删除尚未发布时看到旧 token。
            write_private_json_file_atomic_unlocked(directory / _LEDGER_NAME, ledger)
    return freed


def reserve_owner_batch(manager: object, *, count: int, run_ids: list[str], caps: dict[str, int],
                        now: float | None = None) -> OwnerCapacityDecision | None:
    directory = owner_capacity_dir(manager)
    if directory is None or count <= 0 or not caps:
        return None
    clock = time.time() if now is None else float(now)
    own = _workspace_key(manager.workspace)
    with _owner_transaction(directory):
        ledger = _read_ledger(directory)
        reclaimed = _reclaim_expired(manager, directory, ledger, own, clock)
        workspaces = list(ledger["workspaces"])
        if own not in workspaces:
            workspaces.append(own)
        changed = workspaces != ledger["workspaces"]
        ledger["workspaces"] = workspaces
        active, reserved = _owner_occupancy(manager, directory, ledger, own)
        owner_active = active + reserved
        available = max(0, min(cap - owner_active for cap in caps.values()))
        reservation = None
        if count <= available:
            reservation = OwnerCapacityReservation(uuid.uuid4().hex, directory, own, count,
                                                   clock + _OWNER_RESERVATION_LEASE_SECONDS)
            ledger["reservations"][reservation.reservation_id] = {
                "workspace": own, "run_ids": list(dict.fromkeys(run_ids)), "count": count,
                "reserved_at": clock, "expires_at": reservation.expires_at, "pid": os.getpid(),
            }
            changed = True
        if changed:
            write_private_json_file_atomic_unlocked(directory / _LEDGER_NAME, ledger)
        return OwnerCapacityDecision(reservation is not None, reservation, owner_active, reserved, reclaimed, available)


# LLM: 创建者持根创建锁、发表前调用：账本里预留仍在就继续；已被回收（过期、当时无人持锁、核实未发表）则本批不得发表。
#   回收方同样须持这把根创建锁，所以从核验到发表结束预留不会被拿走。只读，不取 owner 锁（锁序）。
# 函数用途: 核验一条 owner 预留在当前根创建锁事务内仍然有效。
def owner_reservation_held(reservation: OwnerCapacityReservation) -> bool:
    try:
        ledger = _read_ledger(reservation.directory)
    except OwnerCapacityUnavailable:
        return False
    row = ledger["reservations"].get(reservation.reservation_id)
    return bool(row and row["workspace"] == reservation.workspace and row["count"] == reservation.count
                and row["expires_at"] == reservation.expires_at and not row.get("published_pending_index"))


# LLM: 发表结束或放弃后、已退出根创建锁时调用，幂等删除；已发表孩子由各项目索引继续计数。owner 锁忙或账本不可读时
#   保留原预留，租期过后由回收在根创建锁内核实（已发表的 id 不会释放），期间只是多占名额。
# 函数用途: 结清一条 owner 级整批预留，返回是否删除了账本条目。
def release_owner_reservation(reservation: object, *, manager=None) -> bool:
    if not isinstance(reservation, OwnerCapacityReservation):
        return False
    try:
        with _owner_transaction(reservation.directory):
            ledger = _read_ledger(reservation.directory)
            row = ledger["reservations"].get(reservation.reservation_id)
            if row is None:
                return False
            path = Path(reservation.workspace)
            index = (_run_index(manager, reservation.workspace, reservation.workspace) if manager is not None
                     else SubagentRunIndex(path, read_only=True))
            _, known = index.owner_capacity_snapshot(row["run_ids"])
            if _unindexed_locators(path, row["run_ids"], known):
                return False
            del ledger["reservations"][reservation.reservation_id]
            write_private_json_file_atomic_unlocked(reservation.directory / _LEDGER_NAME, ledger)
            return True
    except (OwnerCapacityUnavailable, SubagentRunIndexUnavailable, OSError):
        return False


# LLM: 绑定只在本次提交（锁内重新准备）期间有效，容量快照据此不重复计入自己的预留。
# 函数用途: 把当前整批预留绑定到本线程上下文。
@contextmanager
def bind_owner_reservation(reservation: object):
    rid = reservation.reservation_id if isinstance(reservation, OwnerCapacityReservation) else ""
    token = _BOUND_RESERVATION.set(rid)
    try:
        yield
    finally:
        _BOUND_RESERVATION.reset(token)


# LLM: 无锁快照：账本原子替换读一次，再只读各项目已提交索引，不取任何创建锁或 owner 锁；当前绑定的本批预留不重复计入。
#   供容量预检与未经本预留的递归创建使用，裁决仍以 reserve_owner_batch 的 owner 短事务为准。
# 函数用途: 返回本项目以外各项目的活跃孩子数，加上全部尚未发表的预留名额。
def owner_active_elsewhere(manager: object) -> int:
    directory = owner_capacity_dir(manager)
    if directory is None:
        return 0
    own = _workspace_key(manager.workspace)
    ledger = _read_ledger(directory)
    active, reserved = _owner_occupancy(
        manager, directory, ledger, own, include_own=False, exclude=_BOUND_RESERVATION.get(),
    )
    return active + reserved


__all__ = [
    "OwnerCapacityDecision",
    "OwnerCapacityReservation",
    "OwnerCapacityUnavailable",
    "bind_owner_reservation",
    "owner_active_elsewhere",
    "owner_capacity_dir",
    "owner_reservation_held",
    "release_owner_reservation",
    "reserve_owner_batch",
]
