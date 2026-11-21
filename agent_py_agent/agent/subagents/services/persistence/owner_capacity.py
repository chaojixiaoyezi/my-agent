"""子代理 owner 级整批容量预留：跨项目统计活跃孩子，在根创建锁之前用 owner 短事务原子预留整批名额。"""

# LLM: 60-TUI 2.2/L40：子代理目录按项目工作区哈希分开，原容量只数本项目索引，owner 上限 50 时两个项目可各收 50。
#   账本放在 owner 工作区的宿主服务子树（workspace/runtime/services，配额外），各项目 manager 解析到同一路径；
#   owner 锁只包“回收过期预留→登记本项目→统计→整批写入或整批拒绝”这段短事务，锁序固定为 owner 预留→根创建锁，
#   已持根创建锁或 M/L 时 owner 锁只尝试一次。已发表的孩子由各项目索引计数，预留只占“尚未在索引出现”的名额；
#   崩溃留下的预留须租期已过、且在其根创建锁内核实从未发表才回收，已发表的 run 名额永不释放。
# 模块用途: 提供 owner 级子代理整批预留、在锁核验、幂等释放与无锁占用快照。
from __future__ import annotations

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
    read_json_object_report,
    write_private_json_file_atomic_unlocked,
)
from ....common.opaque_id import validate_opaque_id
from ....common.runtime_gate_registry import current_thread_holds_runtime_gate
from ....concurrency.lock_order import LockLevel, held_locks
from ...coordination import holds_any_creation_guard, try_subagent_creation_guard
from .run_index import SubagentRunIndex

# 整批预留的租期：过期后、且在其根创建锁内核实从未发表，才可被别的 owner 事务回收。
_OWNER_RESERVATION_LEASE_SECONDS = 300
# owner 预留短事务等待 owner 锁的上限；超时按账本忙碌拒绝，本批未启动。
_OWNER_CAPACITY_LOCK_WAIT_SECONDS = 5
# 一次统计最多读取的项目子代理索引数；超出按容量状态不可读拒绝，绝不把没数到的项目当零。
_OWNER_CAPACITY_WORKSPACE_MAX_COUNT = 256
_LEDGER_NAME = "ledger.json"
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
    workspace = getattr(getattr(manager, "home_paths", None), "owner_workspace_dir", None)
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
    report = read_json_object_report(directory / _LEDGER_NAME, context="subagents.owner_capacity")
    if report.load_error is not None:
        raise OwnerCapacityUnavailable(f"owner subagent capacity ledger is unreadable: {directory / _LEDGER_NAME}")
    payload = report.payload
    if not payload:
        return {"schema": 1, "workspaces": [], "reservations": {}}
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
        return stat.S_ISREG(os.lstat(workspace / _INDEX_NAME).st_mode)
    except OSError:
        return False


# LLM: 本项目用 manager 的写者索引；其它项目经写者池打开已存在的索引，只做 WAL 快照读，不取其创建锁——冷读只读实例
#   在租期两端核对完整文件指纹，别的项目正在提交时整读失败，会把并发创建误拒成容量不可读。没有索引文件的项目
#   没有登记过任何 run，返回 None。
# 函数用途: 返回一个项目子代理目录的运行索引。
def _run_index(manager: object, own: str, workspace: str):
    if workspace == own:
        return manager.persistence.run_index
    path = Path(workspace)
    if not _index_exists(path):
        return None
    return SubagentRunIndex(path)


# LLM: 未结提交按 active 保守计入，覆盖不全原样抛出（fail closed）。
# 函数用途: 返回一个项目子代理索引里正在占用名额的 run 数。
def _workspace_active_total(manager: object, own: str, workspace: str) -> int:
    index = _run_index(manager, own, workspace)
    return 0 if index is None else index.active_counts()[0]


# 函数用途: 返回给定 run id 中已在某项目索引登记（pending 或已提交）的集合。
def _known_ids(manager: object, own: str, workspace: str, run_ids: list[str]) -> set[str]:
    if not run_ids:
        return set()
    index = _run_index(manager, own, workspace)
    return set() if index is None else index.known_ids(run_ids)


# LLM: 账本登记（含自定义 subagent_workspace）与标准布局 workspace/runtime/workspaces/*/subagents 的发现取并集，
#   覆盖从未走过本预留的项目（递归创建或升级前的存量孩子）。只 scandir 一层并 lstat 索引文件，不读任务文件。
# 函数用途: 列出本 owner 需要计入容量的全部项目子代理目录（含调用方自己的项目）。
def _counted_workspaces(directory: Path, ledger: dict, own: str) -> list[str]:
    found = dict.fromkeys([own, *ledger["workspaces"]])
    try:
        with os.scandir(directory.parent.parent / "workspaces") as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False) and _index_exists(Path(entry.path) / "subagents"):
                    found.setdefault(_workspace_key(Path(entry.path) / "subagents"))
    except FileNotFoundError:
        pass
    if len(found) > _OWNER_CAPACITY_WORKSPACE_MAX_COUNT:
        raise OwnerCapacityUnavailable("too many subagent workspaces to count owner capacity")
    return list(found)


# LLM: 每条预留只占“尚未在其项目索引出现”的名额；已出现的 id 由索引计数（终态即不再占），不重复计算。
#   读不到该项目索引时按整批未发表保守计入。
# 函数用途: 统计账本中全部预留尚未发表的名额。
def _reserved_slots(manager: object, ledger: dict, own: str, *, exclude: str = "") -> int:
    total = 0
    for reservation_id, row in ledger["reservations"].items():
        if reservation_id == exclude:
            continue
        try:
            visible = _known_ids(manager, own, row["workspace"], row["run_ids"])
        except Exception:  # noqa: BLE001 索引不可读时按整批仍在途计入，只会高估占用
            visible = set()
        total += max(0, row["count"] - len(visible))
    return total


# LLM: 回收证据：租期已过（调用方已判）、能非阻塞拿到该项目根创建锁（没有创建者正持锁发表；创建者发表前又会在同一把锁内
#   复核预留仍在）、预留的 run id 在该项目索引与定位文件里都不存在。已出现的 id 视为已发表，名额继续由索引计数、绝不释放；
#   锁忙、索引不可读或覆盖不全一律视为没有证据。项目目录已不存在时不重建它，视为无处发表。
# 函数用途: 在根创建锁内核实一条过期预留中已发表的 run id；拿不到证据返回 None。
def _published_run_ids(manager: object, own: str, row: dict) -> set[str] | None:
    workspace = Path(row["workspace"])
    if not workspace.is_dir():
        return set()
    with try_subagent_creation_guard(workspace) as acquired:
        if not acquired:
            return None
        try:
            published = _known_ids(manager, own, row["workspace"], row["run_ids"])
        except Exception:  # noqa: BLE001 索引不可读或覆盖不全：没有“从未发表”的证据
            return None
        return published | {run_id for run_id in row["run_ids"] if os.path.lexists(workspace / run_id / "task.json")}


# 函数用途: 回收租期已过且有证据的预留，返回释放的从未发表名额数。
def _reclaim_expired(manager: object, ledger: dict, own: str, now: float) -> int:
    freed = 0
    for reservation_id, row in list(ledger["reservations"].items()):
        if row["expires_at"] > now:
            continue
        published = _published_run_ids(manager, own, row)
        if published is None:
            continue
        del ledger["reservations"][reservation_id]
        freed += max(0, row["count"] - len(published))
    return freed


# LLM: owner 短事务只做：回收过期且核实从未发表的预留→登记本项目（顺带移除已消失的项目）→统计各项目已提交活跃数与未发表
#   预留名额→与每个 owner 级上限比较后整批写入或整批拒绝。不准备模板/工具、不取本项目根创建锁、不调模型。
#   无 owner 范围、空批或没有 owner 级上限时返回 None，调用方沿用原路径。
# 函数用途: 在根创建锁和版本核对之前原子预留一整批子代理名额。
def reserve_owner_batch(manager: object, *, count: int, run_ids: list[str], caps: dict[str, int],
                        now: float | None = None) -> OwnerCapacityDecision | None:
    directory = owner_capacity_dir(manager)
    if directory is None or count <= 0 or not caps:
        return None
    clock = time.time() if now is None else float(now)
    own = _workspace_key(manager.workspace)
    with _owner_transaction(directory):
        ledger = _read_ledger(directory)
        reclaimed = _reclaim_expired(manager, ledger, own, clock)
        workspaces = [item for item in ledger["workspaces"] if item == own or Path(item).is_dir()]
        if own not in workspaces:
            workspaces.append(own)
        changed = bool(reclaimed) or workspaces != ledger["workspaces"]
        ledger["workspaces"] = workspaces
        active = sum(_workspace_active_total(manager, own, item) for item in _counted_workspaces(directory, ledger, own))
        reserved = _reserved_slots(manager, ledger, own)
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
    return reservation.reservation_id in ledger["reservations"]


# LLM: 发表结束或放弃后、已退出根创建锁时调用，幂等删除；已发表孩子由各项目索引继续计数。owner 锁忙或账本不可读时
#   保留原预留，租期过后由回收在根创建锁内核实（已发表的 id 不会释放），期间只是多占名额。
# 函数用途: 结清一条 owner 级整批预留，返回是否删除了账本条目。
def release_owner_reservation(reservation: object) -> bool:
    if not isinstance(reservation, OwnerCapacityReservation):
        return False
    try:
        with _owner_transaction(reservation.directory):
            ledger = _read_ledger(reservation.directory)
            if ledger["reservations"].pop(reservation.reservation_id, None) is None:
                return False
            write_private_json_file_atomic_unlocked(reservation.directory / _LEDGER_NAME, ledger)
            return True
    except (OwnerCapacityUnavailable, OSError):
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
    others = sum(_workspace_active_total(manager, own, item)
                 for item in _counted_workspaces(directory, ledger, own) if item != own)
    return others + _reserved_slots(manager, ledger, own, exclude=_BOUND_RESERVATION.get())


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
