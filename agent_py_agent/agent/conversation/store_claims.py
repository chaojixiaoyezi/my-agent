# LLM: 前后台执行租约仅存于原 claim 文件；领取、续租、同任务恢复和终态提交保持原跨进程原子更新。
# 模块用途: 显式管理执行归属及旧租约归档，供 Gateway、调度器和恢复入口使用，不拥有线程或模型状态。
from __future__ import annotations

import json
import logging
import math
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..common.nofollow_fs import write_chunks_atomic_beneath
from ..contracts.protocol_status import BACKGROUND_CLAIM_FINISH_STATUSES as _FINISH_STATUSES
from ..gateway_parts.daemon_metadata import build_process_identity, process_identity_is_live
from ..gateway_parts.io import locked_file_transition, update_json_file_atomic
from ..runtime_errors import DataCorruptionError, runtime_error_report
from ..settings.defaults import default_config_value
from ..user_space import kept_files
from .models import ConversationThread, new_id
from .store_io import LEDGER_ARCHIVE_DIR, now
from .store_layout import ConversationStorage

_STORE_LOGGER = logging.getLogger("agent.conversation.store")


@dataclass
class _ReleaseGeneration:
    generation: int = 0
    waiters: set[threading.Event] = field(default_factory=set)


_RELEASE_LOCK = threading.Lock()
_RELEASES: dict[Path, _ReleaseGeneration] = {}


@contextmanager
def watch_claim_release(path: Path, wake: threading.Event) -> Iterator[_ReleaseGeneration]:
    """先登记再读持久租约，只为活跃等待者保留进程内发布代次。"""
    with _RELEASE_LOCK:
        release = _RELEASES.setdefault(path, _ReleaseGeneration())
        release.waiters.add(wake)
    try:
        yield release
    finally:
        with _RELEASE_LOCK:
            release.waiters.remove(wake)
            if not release.waiters:
                del _RELEASES[path]


def claim_release_generation(release: _ReleaseGeneration) -> int:
    with _RELEASE_LOCK:
        return release.generation


def _notify_claim_release(path: Path) -> None:
    def notify():
        with _RELEASE_LOCK:
            release = _RELEASES.get(path)
            if release is not None:
                release.generation += 1
                for wake in release.waiters:
                    wake.set()

    ref = kept_files.active_ref(path)
    if ref is None:
        notify()
    else:
        kept_files.after_commit(ref.root, notify, scope="user")


def _is_gateway_claim(claim: dict) -> bool:
    # 早期 Gateway 记录只保存规范任务键，没有运输代次。
    return "gateway_execution_identity" in claim or str(claim.get("task_id") or "").startswith("gateway:")


def _gateway_claim_generation(identity: object) -> tuple[str, int] | None:
    if not isinstance(identity, dict):
        return None
    attempt = identity.get("execution_attempt_id")
    epoch = identity.get("lease_epoch")
    if isinstance(attempt, str) and attempt and type(epoch) is int and epoch > 0:
        return attempt, epoch
    return None


def _claim_transfer_receipt(old: dict, new: dict, proof: object) -> dict | None:
    """原 claim 锁内将请求端的明确接续证据和本地持久代次做 CAS。"""
    if not isinstance(proof, dict):
        return None
    # 1117 的 claim 上没有代次，死去的那一代只记在原请求里；原执行者是不是真的退出了，仍由调用方按登记的进程核对。
    recorded = old if "gateway_execution_identity" in old else {"gateway_execution_identity": proof.get("predecessor")}
    previous = _gateway_claim_generation(recorded["gateway_execution_identity"])
    successor = _gateway_claim_generation(new.get("gateway_execution_identity"))
    request_id = proof.get("request_id")
    thread_id = new["thread_id"]
    if (
        not isinstance(request_id, str) or not request_id
        or old.get("task_id") != new["task_id"] or new["task_id"] != f"gateway:{request_id}"
        or old.get("thread_id") != thread_id or proof.get("thread_id") != thread_id
        or old.get("claim_scope_id") != new["claim_scope_id"]
        or new.get("recover_same_task_only") is not True
        or not isinstance(old.get("claim_id"), str) or not old["claim_id"]
        or previous is None or successor is None
        or previous != _gateway_claim_generation(proof.get("predecessor"))
        or successor != _gateway_claim_generation(proof.get("successor"))
        or successor[0] == previous[0] or successor[1] <= previous[1]
    ):
        return None
    return {
        "request_id": request_id,
        "thread_id": thread_id,
        "predecessor": {"execution_attempt_id": previous[0], "lease_epoch": previous[1]},
        "successor": {"execution_attempt_id": successor[0], "lease_epoch": successor[1]},
        "predecessor_claim_id": old["claim_id"],
    }


# LLM: 保留原租约数字归一规则，不能把解析失败转换成新的生命周期状态。
# 函数用途: 将持久时间数字转换为浮点数，无效值沿用原零值处理。
def float_value(value: object) -> float:
    try:
        parsed = float(value or 0.0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return parsed if math.isfinite(parsed) else 0.0


_INVALID_FINISH_STATUS = "invalid_status"


def running_claim_expiry(claim: dict[str, Any]) -> float:
    """原running租约时钟校验；坏值不是到期或空claim，旧缺省TTL仍沿零值兼容。"""
    raw = claim.get('expires_at', 0.0)
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError) as error:
        raise DataCorruptionError('BACKGROUND_CLAIM_TTL_INVALID: running expires_at is not numeric') from error
    if not math.isfinite(value):
        raise DataCorruptionError('BACKGROUND_CLAIM_TTL_NONFINITE: running expires_at must be finite')
    return value


# LLM: Host-owned claim inputs; recovery affinity adds no permissions or new lease identity.
# 类用途: 表达执行租约及原请求恢复归属，由同一 claim 文件持久保存。
@dataclass(frozen=True)
class BackgroundClaimPayload:
    thread_id: str
    reason: str
    current: float
    lease: int
    task_id: str = ""
    claim_scope_id: str = ""
    owner_process: dict[str, object] = field(default_factory=dict)
    recover_same_task_only: bool = False


# LLM: Emit one canonical claim; omit disabled recovery affinity for ordinary background callers.
# 函数用途: 构造待落盘的租约；恢复专属标记只对宿主明确绑定的请求生效。
def _new_claim(payload: BackgroundClaimPayload) -> dict[str, Any]:
    claim = {
        "schema_version": "background_run_claim.v1",
        "claim_id": new_id("bgclaim"),
        "thread_id": payload.thread_id,
        "claim_scope_id": payload.claim_scope_id or payload.thread_id,
        "task_id": payload.task_id,
        "reason": str(payload.reason or ""),
        "status": "running",
        "phase": "claimed",
        "started_at": payload.current,
        "heartbeat_at": payload.current,
        "expires_at": payload.current + payload.lease,
        "owner_process": dict(payload.owner_process),
        "acquisition": {"reason": "new_claim"},
        "takeover": {"allowed": False, "reason": "claim_running"},
        **({"recover_same_task_only": True} if payload.recover_same_task_only else {}),
    }
    running_claim_expiry(claim)
    return claim


# LLM: 缺省 TTL 仍读既有配置；显式值按原正整数边界归一。
# 函数用途: 计算当前租约长度，不写配置或更改默认值。
def _claim_lease_seconds(value: object) -> int:
    if value is None or value == "":
        value = default_config_value("background_claim_ttl_seconds")
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return max(1, int(default_config_value("background_claim_ttl_seconds")))


# LLM: 只接受协议中明确终态；不从自然语言推断成功或失败。
# 函数用途: 校验调用方提交的 claim 终态。
def _finish_status(value: object) -> str:
    status = str(value or "").strip()
    return status if status in _FINISH_STATUSES else _INVALID_FINISH_STATUS


# LLM: 异常只转诊断字段，不由错误正文决定执行或接管状态。
# 函数用途: 整理租约结束时的错误事实，保持原持久格式。
def _error_payload(value: object) -> dict[str, Any]:
    if isinstance(value, BaseException):
        return {"type": type(value).__name__, "message": str(value)}
    if isinstance(value, dict):
        return {
            "type": str(value.get("type") or value.get("error_type") or ""),
            "message": str(value.get("message") or value.get("error") or ""),
        }
    text = str(value or "").strip()
    return {"type": "", "message": text} if text else {}


# LLM: 接管提示仅由结构化终态派生，不改变租约或授予执行权。
# 函数用途: 为结束回执生成可恢复性说明。
def _takeover_payload(status: str) -> dict[str, Any]:
    if status == "failed":  # CLAIM_STATUS_FAILED
        return {"allowed": True, "reason": "runtime_failed"}
    if status == "cancelled":
        return {"allowed": False, "reason": "user_interrupted"}
    if status == _INVALID_FINISH_STATUS:
        return {"allowed": True, "reason": "runtime_invalid_status"}
    return {"allowed": False, "reason": "run_finished"}


# LLM: 前一租约身份、宿主和错误作为接管证据保留，不能替代当前 claim。
# 函数用途: 保存前一份租约的有限摘要，便于追踪真实接管原因。
def _previous_claim_summary(data: dict[str, Any], current: float) -> dict[str, Any]:
    if not data:
        return {}
    status = str(data.get("status") or "")
    expires_at = float_value(data.get("expires_at"))
    return {
        "claim_id": str(data.get("claim_id") or ""),
        "status": status,
        "reason": str(data.get("reason") or ""),
        "task_id": str(data.get("task_id") or ""),
        "runtime_authority": data.get("runtime_authority"),
        "started_at": float_value(data.get("started_at")),
        "heartbeat_at": float_value(data.get("heartbeat_at")),
        "expires_at": expires_at,
        "expired": bool(expires_at and expires_at <= current),
        "owner_process": dict(data.get("owner_process"))
        if isinstance(data.get("owner_process"), dict)
        else {},
        "last_error": _error_payload(data.get("last_error")),
        "takeover": data.get("takeover")
        if isinstance(data.get("takeover"), dict)
        else _takeover_payload(status),
    }


# LLM: 接管原因只来自旧 claim 的结构化状态与租约时钟；同进程域死进程的提前接管由调用方
# 单独标为 owner_process_stale，跨进程域/旧格式记录仍必须等 TTL。
# 函数用途: 给每次成功获取租约写清“新建、到期或终态接手”的机器原因。
def _claim_acquisition_reason(data: dict[str, Any], current: float) -> str:
    if not data:
        return "new_claim"
    status = str(data.get("status") or "")
    if status == "running" and float_value(data.get("expires_at")) <= current:
        return "lease_expired"
    return f"previous_{status or 'unknown'}"


# LLM: 损坏必须以 load_error 返回，不能伪装成正常空记录后抢占执行。
# 函数用途: 读取原 claim JSON 及明确损坏事实，不写文件。
def _read_claim_report(path: Path) -> tuple[dict[str, Any], dict[str, Any] | None]:
    try:
        raw_text = (
            kept_files.read(path).decode("utf-8")
            if kept_files.active_ref(path) is not None
            else path.read_text(encoding="utf-8")
        )
        payload = json.loads(raw_text)
    except FileNotFoundError:
        return {}, None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return {}, _claim_load_error(exc, path)
    if not isinstance(payload, dict):
        return {}, _claim_load_error(
            DataCorruptionError(f"background claim must be a JSON object: {path}"), path
        )
    if payload.get('status') == 'running':
        try:
            running_claim_expiry(payload)
        except DataCorruptionError as error:
            return {}, _claim_load_error(error, path)
    return payload, None


# LLM: 使用既有错误分类及原路径，不复制另一份业务状态。
# 函数用途: 为读取租约失败附加定位信息。
def _claim_load_error(exc: BaseException, path: Path) -> dict[str, Any]:
    report = runtime_error_report(exc, context="conversation.background_claim.read")
    report["path"] = str(path)
    return report


# LLM: 沿原归档条件：只认协议终态与超过保留期的结束时间；空记录、运行中租约和缺结束时间的记录留在原位。
# 函数用途: 判断一份 claim 快照是否满足原归档条件，不读写文件。
def _stale_finished_claim(claim: dict[str, Any], current: float, retention_seconds: float) -> bool:
    if not claim or str(claim.get("status") or "") not in _FINISH_STATUSES:
        return False
    finished_at = float_value(claim.get("finished_at"))
    return finished_at > 0 and current - finished_at > retention_seconds


def _safe_process_identity_is_live(identity: object) -> bool | None:
    if identity is None or identity == {} or not isinstance(identity, dict):
        return None
    try:
        return process_identity_is_live(identity)
    except (KeyError, TypeError, ValueError):
        return None


def _is_current_process_identity(identity: object) -> bool:
    if not isinstance(identity, dict) or not identity:
        return False
    current_identity = build_process_identity()
    return (
        str(identity.get("host_id") or "") == str(current_identity.get("host_id") or "")
        and identity.get("pid") == current_identity.get("pid")
        and identity.get("start_time") == current_identity.get("start_time")
    )


# LLM: 本进程每个持有车道的执行体在整个持有期都登记 conversation_claim_interrupt_name(claim_id)；
#   未登记即该 claim 的车道已退出。缺 claim_id 按“仍在登记”保守处理。
# 函数用途: 判断本进程持有的 claim 是否仍有车道执行体在场。
def _current_process_lane_registered(data: dict[str, Any]) -> bool:
    from ..concurrency.interrupt import is_interruptible_registered
    from .run_claim import conversation_claim_interrupt_name

    claim_id = str(data.get("claim_id") or "").strip()
    return not claim_id or is_interruptible_registered(conversation_claim_interrupt_name(claim_id))


def _lane_exit_matches_claim(data: dict) -> bool:
    receipt = data.get("lane_exit")
    owner = data.get("owner_process")
    if not isinstance(receipt, dict) or not isinstance(owner, dict) or not data.get("claim_id"):
        return False
    recorded = receipt.get("owner_process")
    return (
        receipt.get("claim_id") == data["claim_id"] and isinstance(recorded, dict)
        and isinstance(owner.get("host_id"), str) and bool(owner["host_id"])
        and type(owner.get("pid")) is int and owner["pid"] > 0
        and type(owner.get("start_time")) in (int, str) and owner["start_time"] != ""
        and recorded == owner
        and all(type(recorded.get(key)) is type(owner.get(key)) for key in ("pid", "start_time", "host_id"))
    )


def _lane_exit_confirmed(data: dict) -> bool:
    return _lane_exit_matches_claim(data) and (
        not _is_current_process_identity(data["owner_process"]) or not _current_process_lane_registered(data)
    )


# LLM: Serialize each claim in the owner store; death/TTL cannot transfer recoverable foreground
# ownership to another task. Terminal cleanup is exact-task CAS, not a directory or quality lock.
# 类用途: 管理前后台共用执行租约，确保重启恢复和请求结束都能正确交接。
class ClaimStore:
    # LLM: 与所有领域共用唯一 storage；线程能力只用于存在性验证，不建立运行或租约副本。
    # 函数用途: 连接执行租约与原线程读取入口，初始化不读写持久文件。
    def __init__(
        self,
        storage: ConversationStorage,
        *,
        require_thread: Callable[[str], ConversationThread],
        load_thread: Callable[[str], ConversationThread | None],
        load_thread_report: Callable[
            [str], tuple[ConversationThread | None, dict[str, Any] | None]
        ] | None = None,
    ) -> None:
        self.storage = storage
        self._require_thread = require_thread
        self._load_thread = load_thread
        self._load_thread_report = load_thread_report


    def _runtime_authority_settled(self, authority: object) -> bool:
        """核验 RuntimeDB 中绑定的 attempt 是否已终态收尾且释放执行锁。"""
        if not isinstance(authority, dict):
            return False
        agent_run_id = str(authority.get("agent_run_id") or "").strip()
        attempt_id = str(authority.get("attempt_id") or "").strip()
        if not agent_run_id or not attempt_id:
            return False
        import sqlite3

        from ..runtime_db.operations import ATTEMPT_STATUS_UNKNOWN, attempt_status_is_terminal
        from ..runtime_db.repository import RuntimeRepository
        from ..runtime_db.schema import runtime_db_path

        # 生产环境 ConversationStorage.root 位于 workspace/runtime/workspaces/<ws>/conversations，
        # 须经 resolve_compact_root().parent 回到真正的 owner_home 定位 runtime.db。
        owner_root = self.storage.resolve_compact_root().parent
        db_path = runtime_db_path(owner_root)
        if not db_path.is_file() and self.storage.compact_root is None:
            direct_db_path = runtime_db_path(self.storage.root)
            if direct_db_path.is_file():
                db_path = direct_db_path
        if not db_path.is_file():
            return False
        try:
            repo = RuntimeRepository(db_path, read_only=True, existing_only=True)
            attempt = repo.get_attempt(attempt_id)
            if attempt is None or str(attempt["agent_run_id"] or "") != agent_run_id:
                return False
            status = str(attempt["status"] or "")
            return (
                attempt_status_is_terminal(status)
                and status != ATTEMPT_STATUS_UNKNOWN
                and float_value(attempt["ended_at"]) > 0
                and repo.get_agent_run_exec_lock(agent_run_id) is None
            )
        except (OSError, sqlite3.Error):
            return False

    def _expired_running_claim_holder_live(
        self, data: dict[str, Any], owner_live: bool | None
    ) -> bool:
        """判断 TTL 已过期但仍为 running 的租约是否由存活执行体持有。"""
        if owner_live is False or owner_live is None:
            return False
        old_claim_id = str(data.get("claim_id") or "").strip()
        if _is_current_process_identity(data.get("owner_process")):
            from ..concurrency.interrupt import is_interruptible_registered
            from .run_claim import conversation_claim_interrupt_name

            return bool(
                old_claim_id
                and is_interruptible_registered(conversation_claim_interrupt_name(old_claim_id))
            )
        return not self._runtime_authority_settled(data.get("runtime_authority"))

    # LLM: L01 拒绝回执只描述“谁挡住了本次领取”，在 claim 锁外按领取时的快照计算，不授予任何执行权；
    #   holder_live 沿 acquire 的同一存活判定（本进程看车道中断名是否仍登记，跨进程看进程与 TTL/RuntimeDB 收尾）。
    # 函数用途: 为调用方的拒绝观察者生成持有者摘要（任务、claim_id、钉住标记、是否仍有存活执行体）。
    def _refusal_summary(self, data: dict[str, Any], current: float) -> dict[str, Any]:
        owner_live = _safe_process_identity_is_live(data.get("owner_process"))
        if data.get("recover_same_task_only") is True and _is_gateway_claim(data):
            holder_live = (
                not data.get("claim_id")
                or (not _lane_exit_confirmed(data) and owner_live is not False)
            )
        elif float_value(data.get("expires_at")) <= current:
            holder_live = self._expired_running_claim_holder_live(data, owner_live)
        elif _is_current_process_identity(data.get("owner_process")):
            holder_live = _current_process_lane_registered(data)
        else:
            holder_live = owner_live is not False
        return {
            "gateway_execution_identity": data.get("gateway_execution_identity"),
            "claim_id": str(data.get("claim_id") or ""),
            "task_id": str(data.get("task_id") or ""),
            "status": str(data.get("status") or ""),
            "recover_same_task_only": data.get("recover_same_task_only") is True,
            "expires_at": float_value(data.get("expires_at")),
            "holder_live": bool(holder_live),
        }

    def foreground_blocks_background(self, thread_id: str, *, current: float) -> bool:
        """只读车道提示。钉住的前台即使过期也只能由原任务恢复或结清。"""
        return self.turn_blocks_background(thread_id, current=current, foreground_only=True)

    def turn_blocks_background(self, thread_id: str, *, current: float, foreground_only: bool,
                               exclude_task_id: str = "") -> bool:
        """只读诊断也可识别同车道的后台回合，前台让行规则保持不变。"""
        try:
            claim, error = self.load_report(thread_id)
        except KeyError:
            return False  # 已删除的会话仍交由原唤醒恢复逻辑裁决。
        if error or claim.get("status") != "running":
            return False
        if exclude_task_id and (claim.get("task_id") == exclude_task_id
                                or claim.get("thread_id") != thread_id
                                or claim.get("claim_scope_id", thread_id) != thread_id):
            return False
        if claim.get("recover_same_task_only") is True:
            return True
        if foreground_only and claim.get("reason") != "user_input" and not _is_gateway_claim(claim):
            return False
        owner_live = _safe_process_identity_is_live(claim.get("owner_process"))
        if running_claim_expiry(claim) > current:
            return owner_live is not False
        return self._expired_running_claim_holder_live(claim, owner_live)

    # LLM: 后台领取要在个人库的写事务里核对恢复事实、再写 claim。续租和收尾都是先拿 claim 的锁再写库，领取也得照这个次序：
    #   先开着写事务再来等锁，两边就各占一样、互相等。记录还是独立文件时不会这样，由 acquire 自己取锁。
    # 函数用途: 领取前先占住这条车道的 claim 记录。
    @contextmanager
    def holding(self, claim_scope_id: str) -> Iterator[None]:
        path = self.storage.background_claim_path(claim_scope_id)
        if kept_files.active_ref(path) is None:
            yield
            return
        with locked_file_transition(path):
            yield

    # LLM: Atomically acquire a claim; only the original host-bound task can resume a pinned claim.
    #   替换前在同一claim锁内把旧终态claim仍被原取消需要的证明存回原SessionTask（claim→task锁序）；失败则不替换。
    #   只有请求代次与 claim 能相互对证，且旧车道确证退出，才允许接续钉住记录。
    #   request["refusal_observer"] 若给出，被拒时在锁外收到持有者摘要（见 _refusal_summary），只作调度提示。
    # 函数用途: 领取执行权；普通后台维持租约接管，尚未收尾的前台请求不因超时被另一执行者抢走。
    def acquire(self, request: dict) -> dict[str, Any] | None:
        thread = self._require_thread(str(request.get("thread_id") or ""))
        return self._acquire(request, thread)

    def _acquire(self, request: dict, thread: ConversationThread) -> dict[str, Any] | None:
        from .session_tasks import SessionTaskStore

        claim_scope_id = str(request.get("claim_scope_id") or thread.thread_id).strip()
        current = now(request.get("now"))
        lease = _claim_lease_seconds(request.get("lease_seconds"))
        task_id = str(request.get("task_id") or "").strip()
        recover_same_task_only = request.get("recover_same_task_only") is True
        if recover_same_task_only and not task_id:
            raise ValueError("恢复专属执行租约必须绑定明确的 task_id")
        claim = _new_claim(
            BackgroundClaimPayload(
                thread_id=thread.thread_id,
                reason=str(request.get("reason") or ""),
                current=current,
                lease=lease,
                task_id=task_id,
                claim_scope_id=claim_scope_id,
                owner_process=build_process_identity(),
                recover_same_task_only=recover_same_task_only,
            )
        )
        gateway_identity = request.get("gateway_execution_identity")
        if gateway_identity is not None:
            claim["gateway_execution_identity"] = dict(gateway_identity)
        claimed = False
        refused_by: dict[str, Any] | None = None
        refusal_observer = request.get("refusal_observer")

        # LLM: Called under the claim JSON lock; affinity is checked before TTL/dead-owner takeover.
        # 函数用途: 原子核对旧租约归属，再按真实租约和宿主状态决定是否替换。
        def updater(data: dict[str, Any]) -> dict[str, Any]:
            nonlocal refused_by
            if data.get('status') == 'running':
                running_claim_expiry(data)
            running = data.get("status") == "running"
            pinned = running and data.get("recover_same_task_only") is True
            if pinned and (not recover_same_task_only or data.get("task_id") != task_id):
                refused_by = data
                return data
            if pinned and _is_gateway_claim(data):
                transfer = _claim_transfer_receipt(data, claim, request.get("claim_transfer"))
                if transfer is not None:
                    old_owner = data.get("owner_process")
                    exited = _lane_exit_confirmed(data)
                    dead = not exited and _safe_process_identity_is_live(old_owner) is False
                    if exited or dead:
                        return accept(data, "same_task_released" if exited else "owner_process_stale", transfer)
                refused_by = data
                return data
            active = running and float_value(data.get("expires_at")) > current
            owner_live = (
                _safe_process_identity_is_live(data.get("owner_process"))
                if running
                else None
            )
            owner_stale = active and owner_live is False
            expired_live_holder = (
                running
                and not active
                and self._expired_running_claim_holder_live(data, owner_live)
            )
            # 保留非 Gateway 的旧同任务租约规则。
            same_task_released = (
                pinned and active and not owner_stale
                and _is_current_process_identity(data.get("owner_process"))
                and not _current_process_lane_registered(data)
            )
            if ((active and not owner_stale) or expired_live_holder) and not same_task_released:
                refused_by = data
                return data
            reason = (
                "owner_process_stale" if owner_stale else
                "same_task_released" if same_task_released else _claim_acquisition_reason(data, current)
            )
            return accept(data, reason)

        def accept(data: dict, reason: str, transfer: dict | None = None) -> dict:
            nonlocal claimed
            # 持原 claim 锁按 claim → task 的顺序保存取消证明，再发表后继。
            SessionTaskStore(self.storage).preserve_terminal_cancellation_claim(data)
            claimed = True
            return {
                **claim,
                "acquisition": {"reason": reason},
                "previous_claim": _previous_claim_summary(data, current),
                **({"transfer": transfer} if transfer is not None else {}),
            }

        updated = update_json_file_atomic(
            self.storage.background_claim_path(claim_scope_id),
            updater,
        )
        if not claimed and refused_by is not None and callable(refusal_observer):
            refusal_observer(self._refusal_summary(refused_by, current))
        return updated if claimed else None

    # LLM: 保留显式 load_error 包装，调用方不能把不可读 claim 当成已释放。
    # 函数用途: 读取指定范围的执行租约。
    def load(
        self,
        thread_id: str,
        *,
        claim_scope_id: str = "",
    ) -> dict[str, Any]:
        claim, load_error = self.load_report(
            thread_id,
            claim_scope_id=claim_scope_id,
        )
        return claim if not load_error else {"load_error": load_error}

    # LLM: 先验证原线程存在，再读取同范围 claim，不改变租约。
    # 函数用途: 向需要区分空记录与坏账的调用方返回数据及错误。
    def load_report(
        self,
        thread_id: str,
        *,
        claim_scope_id: str = "",
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        self._require_thread(str(thread_id or ""))
        selected_scope = str(claim_scope_id or thread_id or "").strip()
        return _read_claim_report(self.storage.background_claim_path(selected_scope))

    # LLM: 只续原 running claim ID，线程不可读或身份冲突保持原失败边界。
    # 函数用途: 延长当前执行租约，并在原文件锁内校验归属。
    def renew(self, request: dict) -> dict[str, Any] | None:
        thread_id = str(request.get("thread_id") or "")
        claim_scope_id = str(request.get("claim_scope_id") or thread_id).strip()
        claim_id = str(request.get("claim_id") or "")
        # 续租只作用于 claim 租约文件（按 thread_id 定位），不需要线程对象。若线程确认缺失
        # （(None, None)），返回 None 让后台心跳线程按既有 `renewed is None → 停机` 契约优雅收尾；
        # 若线程读取返回结构化错误（如短暂 I/O 失败），须在改写租约前抛普通 OSError，
        # 交由心跳既有的租约期重试窗口处理，绝不把读不确定误判为租约永久丢失。
        if self._load_thread_report is not None:
            thread, load_error = self._load_thread_report(thread_id)
            if load_error is not None:
                raise OSError(f"BACKGROUND_THREAD_READ_UNAVAILABLE: {load_error}")
        else:
            thread = self._load_thread(thread_id)
        if thread is None:
            # 真机诊断锚点：把此刻解析出的线程文件绝对路径打出来（=该 store 的会话库根），
            # 一旦真出现「续租时线程缺失」，日志即可证实/排除 supervisor 与请求路的 store 根是否不一致。
            _STORE_LOGGER.warning(
                "background claim renew skipped: conversation thread not readable thread=%s path=%s",
                thread_id,
                self.storage.thread_path(thread_id),
            )
            return None
        current = now(request.get("now"))
        lease = _claim_lease_seconds(request.get("lease_seconds"))
        renewed = False

        # LLM: 在原 claim 文件锁内检查 ID 和 running 状态，迟到心跳不能续新租约。
        # 函数用途: 只更新仍归本执行者的心跳和过期时间。
        def updater(data: dict[str, Any]) -> dict[str, Any]:
            nonlocal renewed
            if data.get('status') == 'running':
                running_claim_expiry(data)
            if (
                str(data.get("claim_id") or "") != str(claim_id or "")
                or str(data.get("status") or "") != "running"
                or _lane_exit_matches_claim(data)
            ):
                renewed = False
                return data
            renewed = True
            updated = {**data, "heartbeat_at": current, "expires_at": current + lease}
            running_claim_expiry(updated)
            return updated

        path = self.storage.background_claim_path(claim_scope_id)
        options = {"blocking": False, "require_existing": True} if request.get("blocking") is False else {}
        claim_exists = kept_files.exists(path) if kept_files.active_ref(path) is not None else path.is_file()
        if options and not claim_exists:
            return None
        try:
            updated = update_json_file_atomic(path, updater, **options)
        except FileNotFoundError:
            if options:
                return None
            raise
        return updated if renewed else None

    def mark_lane_exited(self, thread_id: str, claim_id: str, *, commit_scope=None) -> None:
        """真实车道退出后留下精确凭证，同时拒绝该代次的迟到续租。"""
        if not claim_id:
            return
        path = self.storage.background_claim_path(thread_id)
        recorded = False

        def record(data: dict) -> dict:
            nonlocal recorded
            if (data.get("claim_id") != claim_id or data.get("thread_id") != thread_id
                    or data.get("status") != "running" or data.get("recover_same_task_only") is not True
                    or not _is_current_process_identity(data.get("owner_process"))
                    or _current_process_lane_registered(data)
                    or _lane_exit_matches_claim(data)):
                return data
            recorded = True
            return {**data, "lane_exit": {"claim_id": claim_id, "owner_process": data["owner_process"]}}

        try:
            update_json_file_atomic(path, record, require_existing=True, **({"commit_scope": commit_scope} if commit_scope else {}))
        except FileNotFoundError:
            return
        if recorded:
            _notify_claim_release(path)

    # LLM: Finish by exact claim ID, or by host-published exact task at Gateway terminal commit.
    # Task-only cleanup requires recovery affinity and running state; it cannot close a later task.
    # 函数用途: 原子释放租约并保留真实终态；重启后的失败收尾不依赖线程仍能读取。
    def finish(self, request: dict, *, expected_owner_epoch: int | None = None, commit_scope=None) -> dict[str, Any] | None:
        from ..concurrency.lock_order import LockLevel, path_category
        from ..user_space.owner_epoch import check_store_terminal_epoch

        thread_id = str(request.get("thread_id") or "")
        claim_scope_id = str(request.get("claim_scope_id") or thread_id).strip()
        claim_id = str(request.get("claim_id") or "")
        expected_task_id = str(request.get("expected_task_id") or "").strip()
        finish_recovery_task = request.get("recover_same_task_only") is True
        expected_gateway_identity = request.get("expected_gateway_execution_identity")
        if not claim_id and not (expected_task_id and finish_recovery_task):
            return None
        # 收尾（释放租约/记失败事实）只作用于 claim 文件，不依赖线程仍可读。这条在 `background_claim.run_with_heartbeat`
        # 的 finally 里跑：若线程在长跑中变不可读还硬 `_require_thread`，会二次抛 KeyError 盖掉真正的 run
        # 错误、并再次崩后台清理。改为对已存在的 claim 文件收尾；无 claim 文件则无可收尾直接返回 None。
        claim_path = self.storage.background_claim_path(claim_scope_id)
        if kept_files.active_ref(claim_path) is not None:
            if not kept_files.exists(claim_path):
                return None
        else:
            try:
                claim_path.stat()
            except FileNotFoundError:  # absent: 无 claim 文件则无可收尾直接返回 None
                return None
        current = now(request.get("now"))
        raw_status = request.get("status")
        status = _finish_status(raw_status)
        error = _error_payload(request.get("error"))
        if status == _INVALID_FINISH_STATUS and not error:
            error = {
                "type": "InvalidBackgroundClaimStatus",
                "message": f"unsupported background claim finish status: {raw_status!r}",
            }
        task_id = str(request.get("task_id") or "")
        runtime_facts = (
            request.get("runtime_facts") if isinstance(request.get("runtime_facts"), dict) else {}
        )
        finished = False

        # LLM: Select and finish under one file lock; missing IDs and late task cleanup are no-ops.
        # 函数用途: 在同一原子更新中核对租约身份，避免迟到的旧请求结束新请求的执行权。
        def updater(data: dict[str, Any]) -> dict[str, Any]:
            nonlocal finished
            check_store_terminal_epoch(self.storage, expected_owner_epoch)
            if claim_id and data.get("claim_id") != claim_id:
                return data
            if expected_task_id and (
                data.get("task_id") != expected_task_id or data.get("thread_id") != thread_id
            ):
                return data
            if finish_recovery_task and (
                data.get("recover_same_task_only") is not True or data.get("status") != "running"
            ):
                return data
            # 版本化 claim 的仅任务收尾也必须持有精确代次，避免迟到的旧回调结束新 claim。
            if not claim_id and expected_gateway_identity is None and "gateway_execution_identity" in data:
                return data
            # 旧记录由持有原请求 T 的调用方核验，新记录再核对 claim 自身代次。
            if (expected_gateway_identity is not None and "gateway_execution_identity" in data
                    and data["gateway_execution_identity"] != expected_gateway_identity):
                return data
            if data.get("status") != "running":
                return data
            finished = True
            payload = {
                **data,
                "status": status,
                "phase": status,
                "finished_at": current,
                "heartbeat_at": current,
                "takeover": _takeover_payload(status),
            }
            if runtime_facts:
                payload["last_runtime_facts"] = runtime_facts
            if task_id:
                payload["task_id"] = task_id
            if error:
                payload["last_error"] = error
            return payload

        with path_category(claim_path, LockLevel.TASK_STORE):
            updated = update_json_file_atomic(claim_path, updater, **({"commit_scope": commit_scope} if commit_scope else {}))
        if finished:
            _notify_claim_release(claim_path)
        return updated if finished else None

    # LLM: 只归档已终态且超过原保留期的 claim；坏账、运行中租约和缺少结束时间的记录保持原位。
    #   锁外快照只作廉价预筛；重读、保留期复核、原取消证明检查点与 JSON 移动在同一原 claim 迁移锁内完成，
    #   等待中的 acquire 只能看到移动前的旧终态或移动后的空位。稳定 .lock sidecar 留原位交孤儿锁清扫回收。
    # 函数用途: 在既有维护周期移动旧租约 JSON，不移动锁文件、不启动独立后台任务或影响执行权。
    def archive_stale(self, *, current: float, retention_seconds: float) -> int:
        archived_claims = 0
        archive_dir = self.storage.background_claims_dir.parent / LEDGER_ARCHIVE_DIR / "claims"
        if kept_files.active_dir(self.storage.background_claims_dir) is not None:
            paths = [
                self.storage.background_claims_dir / name
                for name in kept_files.listing(self.storage.background_claims_dir, "*.json")
            ]
        else:
            paths = sorted(self.storage.background_claims_dir.glob("*.json"))
        for path in paths:
            claim, error = _read_claim_report(path)
            if error is not None or not _stale_finished_claim(claim, current, retention_seconds):
                continue
            if self._archive_released_claim(path, archive_dir, current=current, retention_seconds=retention_seconds):
                archived_claims += 1
        return archived_claims

    # LLM: 一个原claim迁移锁覆盖"判定→检查点→rename"，释放锁前不留可被后继 acquire 插入的间隙（claim→task锁序）。
    #   锁、读、检查点或 rename 失败都只保留原 claim 与锁文件，原身份不被替换，下次维护重试。
    # 函数用途: 在原 claim 锁内复核并只移动 JSON 正文，返回本次是否确实移入归档。
    def _archive_released_claim(self, path: Path, archive_dir: Path, *, current: float,
                                retention_seconds: float, blocking: bool = True) -> bool:
        moved = False
        try:
            with locked_file_transition(path, blocking=blocking):
                if not self._retained_for_cancellation(path, current=current, retention_seconds=retention_seconds):
                    ref = kept_files.active_ref(path)
                    if ref is not None:
                        raw = kept_files.read(path)
                        parts = (archive_dir / path.name).relative_to(ref.root).parts
                        with ExitStack() as changes:
                            # 临时件落稳再核原版。替换失败时随事务还原租约。
                            def retire():
                                changes.enter_context(kept_files.transaction(
                                    ref.root, scope="user", wait_ms=None if blocking else 0))
                                kept_files.remove(path)

                            write_chunks_atomic_beneath(ref.root, parts, (raw,), before_replace=retire)
                    else:
                        archive_dir.mkdir(parents=True, exist_ok=True)
                        path.rename(archive_dir / path.name)
                    moved = True
        except Exception as exc:  # noqa: BLE001 - 维护失败只保留原claim，不丢证据也不中断其它归档
            if not blocking:
                raise
            _STORE_LOGGER.warning("background claim retained: archive transition failed path=%s error=%r",
                                  path, exc)
        return moved

    # LLM: 调用方必须已持有 locked_file_transition(path)；不按锁外旧快照行动，锁内重读并复核归档条件，
    #   再由原取消账判断是否仍需此证明。需要证明(True)、坏账或已被后继替换都保留；异常上抛给持锁调用方。
    # 函数用途: 判定过期终态claim是否须为未结取消继续保留，不移动文件。
    def _retained_for_cancellation(self, path: Path, *, current: float, retention_seconds: float) -> bool:
        from .session_tasks import SessionTaskStore

        claim, error = _read_claim_report(path)
        if error is not None or not _stale_finished_claim(claim, current, retention_seconds):
            return True
        return SessionTaskStore(self.storage).preserve_terminal_cancellation_claim(claim)
