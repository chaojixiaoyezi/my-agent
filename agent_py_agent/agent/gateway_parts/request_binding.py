# LLM: Gateway 绑定与一次观察只使用宿主确认的 thread/task/run/attempt；T/JSON 锁及 claim 释放顺序不变，建议不授予执行权。
# 模块用途: 将精确请求接到原执行车道、运行身份和观察标记，保留原原子更新与停止裁决，不复制生命周期。
from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from ..common.fast_dataclass import fast_frozen
from ..concurrency.interrupt import is_interrupted
from ..concurrency.lock_order import LockLevel
from ..conversation.run_claim import (
    ConversationLaneDeferred,
    ConversationRunLaneRequest,
    claim_heartbeat_interval_seconds,
    conversation_run_lane,
)
from ..owner_activity_index import orphan_changes
from ..runtime_db.repository import current_request_stage_timing
from ..runtime_errors import DataCorruptionError
from ..user_space import kept_files
from . import request_timeline
from .io import (
    gateway_record_exists,
    gateway_turn_transition,
    read_json_file_report,
    try_gateway_turn_transition,
    try_locked_file_transition,
    update_json_file_atomic,
)
from .owner_retention import gateway_terminal_exists
from .paths import (
    gateway_paths_from_root,
)
from .recovery import _ACTIVE_TURN_RECOVERY_SCHEMA
from .request_errors import (
    ConversationPersistenceError,
    GatewayHistoryRecoveryProofUnavailable,
    GatewayStoppedBeforeRuntimeBinding,
)
from .request_event_hub import subscribe_request_wake

if TYPE_CHECKING:
    from ..path_access_policy import DelegableScope
    from ..tooling.registry_workspace import WorkspaceRef
    from . import request_context

_GATEWAY_FOREGROUND_CLAIM_REASON = "gateway_foreground_turn"
MODEL_OBSERVATION_KEY = "model_selection_observation"
CAPABILITY_OBSERVATION_KEY = "capability_presentation_observation"
# 一条请求最多保留 8 条能力观测记录：正常每轮一次，防异常循环撑爆。
_CAPABILITY_OBSERVATION_LIMIT_COUNT = 8
# 前台请求等会话执行车道的最长秒数（L01）：到期归还准入名额、请求回队，不持名额无限等 claim。
GATEWAY_CLAIM_WAIT_SECONDS = 30.0


# LLM: 只更新同 request/transport attempt/epoch 的顶层遥测，不写签名 metadata、状态或租约；T→JSON 顺序保持。
# 函数用途: 原子记一段受理到开工时间，并同步本请求 attempt 遥测上下文。
def record_gateway_request_stage(path: Path, request: dict, stage: str, *, at: float | None = None) -> dict:
    expected, update, result = _gateway_stage_update(path, request, stage, at)
    paths = gateway_paths_from_root(path.parent.parent.parent)
    write_started = time.monotonic()
    with gateway_turn_transition(paths, expected[0]):
        locked_at = time.monotonic()
        update_json_file_atomic(path, update, require_existing=True)
    return _publish_gateway_stage(request, expected, result, write_started, locked_at)


# LLM: 阶段时间只是遥测，不为它单独提交：先记在本次执行的请求对象和共用的那一份上，由紧接着的 bind_conversation_claim、
#   bind_runtime_authority 合进热记录；收尾时 flush_gateway_request_stages 再对一次，已经都在就什么也不写。
# 函数用途: 记下一段受理到开工时间，暂不落盘。
def note_gateway_request_stage(path: Path, request: dict, stage: str, *, at: float | None = None) -> dict:
    _, update, result = _gateway_stage_update(path, request, stage, at)
    update(request)
    _share_stage_timing(result)
    return result


# 函数用途: 收尾前把还只在内存里的阶段时间补进热记录，终态照它抄；绑定时已经写进去的不再写。
def flush_gateway_request_stages(path: Path, request: dict) -> None:
    bound = request.get("runtime_authority")
    if (isinstance(bound, dict) and bound.get("gateway_execution_attempt_id") == request.get("execution_attempt_id")
            or not request.get("request_stage_timing") or not gateway_record_exists(path)):
        return
    try:
        record_gateway_request_stage(path, request, "")
    except FileNotFoundError:  # absent: 停止或接管已经把这条热记录收走，没有可补的地方
        return


def _gateway_stage_update(path, request, stage, at, *, execution_attempt_id: str | None = None):
    """Prepare one strict request/attempt/epoch merge; publish only after the atomic write. An empty stage only carries the noted ones."""
    if execution_attempt_id is None:
        execution_attempt_id = str(request.get("execution_attempt_id") or "")
    expected = (str(request.get("id") or path.stem), execution_attempt_id, request.get("lease_epoch", 0))
    observed = time.time() if at is None else float(at)
    result = {}
    root = path.parent.parent.parent
    ingress = {}
    if stage == "dispatched_at":
        from ..observability.message_stage_timeline import ingress_times

        # 入站记录会被清理；派发时把平台创建与适配器接收时间抄进请求记录，时间线以后仍可读。
        ingress = ingress_times(root, request)

    # LLM: 原子更新内重核准确代次，旧 worker 不得把阶段覆盖到新 lease；遥测不授控制权。
    # 函数用途: 合并当前代的单个时间点和已经可算的阶段耗时。
    def update(current):
        identity = (str(current.get("id") or path.stem), str(current.get("execution_attempt_id") or ""), current.get("lease_epoch", 0))
        if identity != expected:
            return current
        # 派发时记下的几段只在派发方手里，从本次执行共用的那一份取来，随这次写入一起落盘。
        for previous in (request.get("request_stage_timing"), current_request_stage_timing(), current.get("request_stage_timing")):
            if (isinstance(previous, dict) and previous.get("execution_attempt_id") == expected[1]
                    and previous.get("lease_epoch") == expected[2]):
                result.update(previous)
        result.update({"request_id": expected[0], "execution_attempt_id": expected[1], "lease_epoch": expected[2]})
        accepted = current.get("created_at") or current.get("submitted_at")
        result.setdefault("accepted_at", float(accepted) if accepted else None)
        if stage:
            result.setdefault(stage, observed)
        first_claimed = current.get("first_claimed_at")
        current_claimed = current.get("lease_started_at")
        current_ready = current.get("attempt_ready_at")
        if type(first_claimed) in (int, float) and first_claimed > 0:
            result.setdefault("first_claimed_at", first_claimed)
        if type(current_claimed) in (int, float) and current_claimed > 0:
            result.setdefault("attempt_claimed_at", current_claimed)
        if type(current_ready) in (int, float) and current_ready > 0:
            result.setdefault("attempt_ready_at", current_ready)
        for key, value in ingress.items():
            result.setdefault(key, value)
        queue_start, queue_end = (
            ("attempt_ready_at", "attempt_claimed_at")
            if "attempt_ready_at" in result else ("accepted_at", "dispatched_at")
        )
        for key, start, end in (("adapter_to_accept_ms", "adapter_received_at", "accepted_at"),
                                ("queue_wait_ms", queue_start, queue_end),
                                ("first_claim_wait_ms", "accepted_at", "first_claimed_at"),
                                ("request_age_at_claim_ms", "accepted_at", "attempt_claimed_at"),
                                ("attempt_claim_to_dispatch_ms", "attempt_claimed_at", "dispatched_at"),
                                ("agent_init_ms", "dispatched_at", "owner_agent_ready_at"),
                                ("lock_wait_ms", "lock_wait_started_at", "lock_acquired_at")):
            if result.get(start) is not None and result.get(end) is not None:
                result[key] = max(0.0, (result[end] - result[start]) * 1000.0)
        if result.get("provider_created_at") is not None and result.get("adapter_received_at") is not None:
            # 平台时钟与本机时钟不同源，保留带符号差值；负数表示平台时钟领先本机。
            result["provider_to_adapter_ms"] = (result["adapter_received_at"] - result["provider_created_at"]) * 1000.0
        current["request_stage_timing"] = result
        return current

    return expected, update, result


def _share_stage_timing(result):
    active = current_request_stage_timing()
    if active is not None:
        active.update(result)


def _publish_gateway_stage(request, expected, result, write_started, locked_at):
    # R3：阶段记录本身就是本请求的持久化写入；取 T 锁的等待单列，供时间线判别锁争用。
    request_timeline.add_db_write(expected[0], (time.monotonic() - write_started) * 1000.0, kind="stage_record",
                                  attempt_id=expected[1], lock_wait_ms=(locked_at - write_started) * 1000.0)
    if result:
        request["request_stage_timing"] = result
        _share_stage_timing(result)
    return result


def record_gateway_request_progress(path: Path, request: dict, *, thread_id: str,
                                    phase: str, status_message: str, tool_rounds: int,
                                    transition: GatewayActiveTurnTransition | None = None) -> bool:
    """原请求当前执行代次只合并显示标量，终态仍由原 worker 提交。"""
    request_id = str(request.get("id") or path.stem)
    attempt_id = str(request.get("execution_attempt_id") or "")
    if not attempt_id:
        return False
    transition = transition or GatewayActiveTurnTransition(path, request_id, attempt_id)
    if (transition.request_path, transition.request_id, transition.execution_attempt_id) != (path, request_id, attempt_id):
        return False
    updated = False

    def update(current: dict) -> dict:
        nonlocal updated
        binding = current.get("conversation_runtime") or current.get("conversation_claim")
        if (not isinstance(binding, dict) or binding.get("request_id") != request_id
                or binding.get("thread_id") != thread_id
                or current.get("lease_epoch", 0) != request.get("lease_epoch", 0)):
            return current
        current.update(status_phase=phase, status_message=status_message, updated_at=time.time(),
                       tool_rounds=max(int(current.get("tool_rounds") or 0), tool_rounds))
        updated = True
        return current

    write_started = time.monotonic()
    try:
        # writer 的提交锁内也会发布活动；不能等持有 T、正在收口同一 writer 的线程。
        transition("reserve", lambda: update_json_file_atomic(path, update, require_existing=True), blocking=False)
    except (OSError, InterruptedError, TypeError, ValueError):
        # 展示遥测失败不能使模型回合失败，也不能绕过原关闭/撤权门重建 processing。
        return False
    if updated:
        request_timeline.add_db_write(request_id, (time.monotonic() - write_started) * 1000.0,
                                      kind="progress_record", attempt_id=attempt_id)
    return updated


# LLM: This writer is the only bridge from a promoted conversation task back to the exact
# claimed Gateway request. Keep the durable request file and the live request object identical,
# otherwise an inline Compact retry loses active-turn authority and leaves wake policies alive.
#   RuntimeDB 身份另由 bind_runtime_authority 原样投影，展示任务不能覆盖执行绑定。
# 类用途: 保存本轮展示任务与实际执行绑定，分别供会话展示和精确恢复使用，互不反推。
@dataclass(frozen=True)
class GatewayTaskBindingWriter:
    """Publish live request -> durable task lineage for /status, /btw and /stop."""

    request_path: Path
    request_id: str
    request: dict | None = None
    execution_attempt_id: str = ""
    delegable_scope: DelegableScope | None = field(default=None, kw_only=True, repr=False)
    workspace_ref: WorkspaceRef | None = field(default=None, kw_only=True, repr=False)

    # LLM: Publish the exact request/thread lane before acquiring its recoverable claim. This
    # write-ahead binding lets the sole terminalizer release it even after a crash before execution.
    # 函数用途: 先保存请求的执行车道归属，避免进程中断后留下无法释放的租约。
    def bind_conversation_claim(self, thread_id: str, *, legacy_dead_epoch: int | None = None,
                                wait_started_at: float | None = None) -> bool:
        if not self.request_id or not thread_id:
            raise ValueError("执行车道必须绑定 request_id 与 thread_id")
        binding = {
            "schema_version": "gateway_conversation_claim.v1",
            "request_id": self.request_id,
            "thread_id": thread_id,
            "task_id": f"gateway:{self.request_id}",
        }

        timing = None
        if legacy_dead_epoch is not None and not isinstance(self.request, dict):
            raise ConversationPersistenceError("缺少原请求的恢复证明，请核对原请求后恢复。")
        if wait_started_at is not None and isinstance(self.request, dict):
            # 车道已解析缺省代次；显式冲突不能被回退值掩盖，落盘时仍精确核对原请求与租约。
            live_attempt = str(self.request.get("execution_attempt_id") or "").strip()
            if live_attempt and live_attempt != self.execution_attempt_id:
                raise ConversationPersistenceError("执行车道的请求代次已变化")
            timing = _gateway_stage_update(self.request_path, self.request, "lock_wait_started_at", wait_started_at,
                                           execution_attempt_id=self.execution_attempt_id)
            write_started = time.monotonic()

        # LLM: Preserve queue fields under T plus JSON lock; an existing binding cannot change thread.
        # 函数用途: 持久保存唯一请求归属，恢复不能改绑其他会话，失败就不领取执行权。
        def persist() -> bool:
            if timing is not None:
                locked_at = time.monotonic()

            # LLM: The existing binding is write-ahead authority, not an overwriteable projection.
            # 函数用途: 在原子更新中校验旧绑定，防止恢复失败时丢掉待清理的原始车道。
            def update(current: dict) -> dict:
                previous = current.get("conversation_claim")
                if previous is not None and previous != binding:
                    raise ConversationPersistenceError("恢复执行车道与原请求绑定不一致")
                updates = {"conversation_claim": binding}
                if legacy_dead_epoch is not None:
                    if any(current.get(key) != self.request.get(key) for key in (
                            "active_turn_recovery", "runtime_authority", "lease_epoch")):
                        raise ConversationPersistenceError("恢复证明的原始请求已变化，请核对原请求后恢复。")
                    updates["active_turn_recovery"] = {**current["active_turn_recovery"],
                                                       "dead_lease_epoch": legacy_dead_epoch}
                if timing is not None:
                    _, merge_stage, result = timing
                    merge_stage(current)
                    if not result:
                        raise ConversationPersistenceError("执行车道的请求代次已变化")
                return {**current, **updates}

            saved = update_json_file_atomic(
                self.request_path, update, require_existing=True,
            )
            if isinstance(self.request, dict):
                self.request["conversation_claim"] = dict(binding)
                if legacy_dead_epoch is not None:
                    self.request["active_turn_recovery"] = saved["active_turn_recovery"]
                if timing is not None:
                    _publish_gateway_stage(self.request, timing[0], timing[2], write_started, locked_at)
            return True

        return GatewayActiveTurnTransition(
            self.request_path, self.request_id, self.execution_attempt_id,
        )("bind_conversation_claim", persist)

    # LLM: Only core's actual DB binding calls this method, before any model/tool side effect.
    # Preserve unrelated queue fields under the exact transport-attempt transition; failure must
    # prevent execution. RuntimeDB revalidates this projection on recovery, it grants no new scope.
    # 函数用途: 将真实 task/run/attempt 原样落到本轮请求，避免旧项目展示编号误导重启恢复。
    def bind_runtime_authority(self, binding: dict[str, str]) -> bool:
        keys = ("task_id", "run_id", "agent_run_id", "attempt_id")
        if binding.get("invocation_run_id") != self.request_id or not all(
            isinstance(binding.get(k), str) and binding[k].strip() for k in keys
        ):
            return False
        payload: dict[str, object] = {
            "schema_version": "gateway_runtime_authority.v1",
            "request_id": self.request_id,
            "gateway_execution_attempt_id": self.execution_attempt_id,
            **{key: binding[key] for key in keys},
        }
        if self.delegable_scope is not None:
            payload["delegable_scope"] = self.delegable_scope.to_record()
        if self.workspace_ref is not None:
            payload["workspace_ref"] = self.workspace_ref.to_record()
        # 领到车道的时间随这次绑定一起落盘；代次对不上时合并自己不做事，绑定仍按下面的规则裁决。
        carry_stages = (_gateway_stage_update(self.request_path, self.request, "", None,
                                              execution_attempt_id=self.execution_attempt_id)[1]
                        if isinstance(self.request, dict) and (self.request.get("request_stage_timing")
                                                               or current_request_stage_timing()) else dict)

        # LLM: T is held by the caller; the JSON lock preserves concurrent heartbeat fields.
        # 函数用途: 在当前回合锁内只更新执行绑定，不覆盖租约、停止标记或展示任务。
        def persist() -> bool:
            def update(current: dict) -> dict:
                stop_operation_id = current.get("tool_stop_fence")
                if stop_operation_id:
                    epoch = current.get("lease_epoch")
                    if (type(stop_operation_id) is str and type(epoch) is int and epoch > 0
                            and self.execution_attempt_id and "runtime_authority" not in current
                            and current.get("id") == self.request_id
                            and current.get("execution_attempt_id") == self.execution_attempt_id):
                        raise GatewayStoppedBeforeRuntimeBinding(
                            self.request_id, self.execution_attempt_id, epoch, stop_operation_id,
                        )
                    raise InterruptedError("此请求已由停止回执冻结，尚未进入模型或工具")
                previous = current.get("runtime_authority")
                if isinstance(previous, dict):
                    for key in ("delegable_scope", "workspace_ref", "staged_deliverables"):
                        if key not in previous:
                            continue
                        retained = previous[key]
                        if key in payload and payload[key] != retained:
                            raise ConversationPersistenceError("恢复请求的目录与原受理快照不一致")
                        payload[key] = retained
                return {**carry_stages(current), "runtime_authority": payload}

            gateway_root = gateway_paths_from_root(self.request_path.parent.parent.parent).root
            with kept_files.one_commit(gateway_root, durable=False):
                update_json_file_atomic(self.request_path, update, require_existing=True)
                orphan_changes.join_commit(gateway_root)
            if isinstance(self.request, dict):
                self.request["runtime_authority"] = dict(payload)
            return True

        return GatewayActiveTurnTransition(
            self.request_path, self.request_id, self.execution_attempt_id,
        )("bind_runtime_authority", persist)

    # LLM: 同一目标只保留一条采用意图。已有不同意图时先在锁外按原资产账核对：已被采用的精确版本保持绑定；
    #   确认未被采用（被拒或从未生效）的旧意图由新意图替换；核对不了（PermissionError）不替换。
    #   锁内按整行比对确认旧意图未变（CAS），不在文件锁内读业务账。
    # 函数用途: 原工具通过审批后，在采用前把目标和精确版本记入原请求绑定，并协调被拒旧意图。
    def remember_staged_delivery(self, phase: dict[str, str], *,
                                 is_accepted: Callable[[dict], bool] | None = None) -> None:
        transition = GatewayActiveTurnTransition(self.request_path, self.request_id, self.execution_attempt_id)
        incumbent = next((row for row in self._staged_rows() if row["destination"] == phase["destination"]), None)
        superseded = None
        if incumbent is not None and incumbent != phase:
            try:
                accepted = is_accepted is not None and is_accepted(incumbent)
            except PermissionError as error:
                raise ConversationPersistenceError(
                    f"原请求已为该目标绑定另一份暂存清单，且无法核对其采用结果（{error}）") from error
            if is_accepted is None or accepted:
                raise ConversationPersistenceError("原请求已为该目标绑定另一份已采用的暂存清单")
            superseded = incumbent

        def persist():
            def update(current):
                authority = gateway_runtime_authority(current, self.request_id)
                if not authority or authority["gateway_execution_attempt_id"] != self.execution_attempt_id:
                    raise ConversationPersistenceError("暂存清单与当前请求执行绑定不一致")
                previous = authority.get("staged_deliverables", [])
                kept = []
                for row in previous:
                    if row["destination"] == phase["destination"]:
                        if row == phase:
                            return current
                        if row != superseded:
                            raise ConversationPersistenceError("原请求已为该目标绑定另一份暂存清单")
                        continue
                    kept.append(row)
                return {**current, "runtime_authority": {**authority, "staged_deliverables": [*kept, phase]}}

            saved = update_json_file_atomic(self.request_path, update, require_existing=True)
            if isinstance(self.request, dict):
                self.request["runtime_authority"] = saved["runtime_authority"]

        transition("bind_staged_delivery", persist)

    # LLM: 只在原采用确认写入前被拒（not_started）后调用；只移除整行相同的本次意图，其它行与已换代意图不动。
    # 函数用途: 释放被确认拒绝的采用意图，使其不再投影为本请求的交付义务。
    def release_staged_delivery(self, phase: dict[str, str]) -> None:
        transition = GatewayActiveTurnTransition(self.request_path, self.request_id, self.execution_attempt_id)

        def persist():
            def update(current):
                authority = gateway_runtime_authority(current, self.request_id)
                if not authority or authority["gateway_execution_attempt_id"] != self.execution_attempt_id:
                    raise ConversationPersistenceError("暂存清单与当前请求执行绑定不一致")
                previous = authority.get("staged_deliverables", [])
                if phase not in previous:
                    return current
                kept = [row for row in previous if row != phase]
                return {**current, "runtime_authority": {**authority, "staged_deliverables": kept}}

            saved = update_json_file_atomic(self.request_path, update, require_existing=True)
            if isinstance(self.request, dict):
                self.request["runtime_authority"] = saved["runtime_authority"]

        transition("release_staged_delivery", persist)

    def _staged_rows(self) -> list[dict]:
        current = read_json_file_report(self.request_path, context="gateway.staged_delivery.read").payload
        authority = gateway_runtime_authority(current, self.request_id) if isinstance(current, dict) else {}
        rows = (authority or {}).get("staged_deliverables")
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def staged_delivery_contract(self) -> dict | None:
        authority = gateway_runtime_authority(self.request, self.request_id) if self.request is not None else {}
        rows = authority.get("staged_deliverables")
        if not rows:
            return None
        # 只投影路径义务；子任务暂存摘要留在 staged_deliverables 作为独立证据，不能顶替父任务声明的摘要。
        return {"required_file_refs": [{"path": row["destination"]} for row in rows],
                "staged_deliverables": rows}

    # LLM: 只读：audit_records 工具经当前运行参数找到本写入器调用；队列目录来自本写入器的请求路径（原 Gateway 队列），
    #   不接受模型参数，也不信任 agent 自身的 Gateway 配置；实现归 request_audit_records，不写任何文件。
    # 函数用途: 为审计工具提供指定会话在请求记录里的决策观察。
    def decision_audit_observations(self, *, thread_owners: dict[str, str], since: float, limit: int) -> dict:
        from .request_audit_records import decision_observation_records

        paths = gateway_paths_from_root(self.request_path.parent.parent.parent)
        return decision_observation_records(paths, thread_owners=thread_owners, since=since, limit=limit)

    # LLM: 只读：与 decision_audit_observations 同一队列来源；query.allowed_owners=None 只能由已通过跨用户许可的调用方传入。
    # 函数用途: 为审计工具提供请求结果（状态、错误码、渠道、归属 owner）。
    def request_audit_outcomes(self, query: object) -> dict:
        from .request_audit_records import request_outcome_records

        paths = gateway_paths_from_root(self.request_path.parent.parent.parent)
        return request_outcome_records(paths, query)

    def message_lifecycle_records(self, query: object) -> dict:
        """仅从本次领取的 Gateway 根连接原生命周期记录。"""
        from .request_audit_records import message_lifecycle_records
        paths = gateway_paths_from_root(self.request_path.parent.parent.parent)
        return message_lifecycle_records(paths, query)

    # LLM: 任务晋升只能回写同一请求；原子持久写成功后再更新共享内存对象，失败不伪造绑定。
    # 函数用途: 接收运行时确认的任务链接，让本轮 Compact 重试和重启恢复使用相同归属。
    def __call__(self, link: object) -> bool:
        selected_thread_id = str(getattr(link, "thread_id", "") or "")
        selected_task_id = str(getattr(link, "task_id", "") or "")
        selected_task_path = str(getattr(link, "task_path", "") or "")
        if isinstance(self.request, dict):
            explicit_request_id = str(
                self.request.get("id") or self.request.get("request_id") or ""
            ).strip()
            if explicit_request_id and explicit_request_id != self.request_id:
                return False
        updated = persist_gateway_request_task_binding(
            self.request_path,
            self.request_id,
            thread_id=selected_thread_id,
            task_id=selected_task_id,
            task_path=selected_task_path,
        )
        if updated and isinstance(self.request, dict):
            self.request["conversation_runtime"] = {
                "request_id": self.request_id,
                "thread_id": selected_thread_id,
                "task_id": selected_task_id,
                "task_path": selected_task_path,
            }
        return updated


@fast_frozen
@dataclass(frozen=True, slots=True)
class GatewayActiveTurnTransition:
    request_path: Path
    request_id: str
    execution_attempt_id: str

    def subscribe_input_wake(self, request_id: str, wake: Callable[[], None]) -> Callable[[], None] | None:
        """已提交的输入只提示原请求复读邮箱，提示本身不取得消费权。"""
        if not request_id or request_id != self.request_id:
            return None
        root = self.request_path.parent.parent.parent
        return subscribe_request_wake(root, request_id, wake, kinds=("input",))

    # LLM: Caller supplies only an in-memory mailbox operation. This method owns T, re-reads the
    # exact hot request, and applies phase-specific admission: reserve/submit require open, while
    # provider ACK/explicit rejection cleanup may finish the same attempt after stop marked closing.
    # 函数用途: 按补充消息阶段校验精确执行代次，并与停止、终态收口串行。
    def __call__(self, phase: str, operation, *, blocking: bool = True):
        with self.scope(phase, blocking=blocking):
            return operation()

    # LLM: scope保持原T实读和C生命周期短门覆盖整个file-only body；W仍用原冻结binding，不签发新许可，不包网络等待。
    # 函数用途: 为显式短事务提供原回合边界，模型提交callback继续经同一__call__。
    @contextmanager
    def scope(self, phase: str, *, blocking: bool = True):
        phase_name = str(phase or "").strip().lower()
        allow_closing = phase_name in {"acknowledge", "restore", "release"}
        root = self.request_path.parent.parent.parent
        paths = gateway_paths_from_root(root)
        boundary = (gateway_turn_transition(paths, self.request_id) if blocking else
                    gateway_turn_transition(paths, self.request_id, blocking=False))
        with boundary:
            report = read_json_file_report(
                self.request_path,
                context="gateway.active_turn_transition.read",
            )
            payload = report.payload
            turn_phase = str(payload.get("turn_phase") or "open").strip().lower()
            try:
                if (
                    report.load_error is not None
                    or not payload
                    or str(payload.get("id") or self.request_path.stem) != self.request_id
                    or str(payload.get("status") or "") != "processing"
                    or turn_phase not in ({"open", "closing"} if allow_closing else {"open"})
                    or (payload.get("cancel_requested") is True and not allow_closing)
                    or str(payload.get("execution_attempt_id") or "") != self.execution_attempt_id
                    # 原请求仍在 processing 且持 T：封存方在 T 内核到 in-flight 就不移走热终态，热 lstat 已精确，
                    # 不在每次插话/工具等待转移里读封存索引（索引写者提交时只会多一次锁竞争）。
                    or gateway_terminal_exists(paths, f"{self.request_id}.json", include_sealed=False)
                ):
                    raise InterruptedError("Gateway active turn closed before provider admission")
            except DataCorruptionError as exc:
                # 终态未知沿原中断路径拒绝 provider 准入，不能重新提交模型。
                raise InterruptedError("Gateway active turn closed before provider admission") from exc
            yield payload


# LLM: 观察标记属于原请求事实，仅准确 attempt/车道下可写；它不是模型选择、恢复权限或执行快照。
# 类用途: 在原回合事务内预留一次模型建议并记录脱敏回执，崩溃后的同请求不会再次请求决策模型。
@dataclass(frozen=True)
class GatewayModelObservationWriter:
    context: object
    thread_id: str
    claim_id: str
    operation_id: str

    # LLM: 先写再发，既存任何标记均不重放；T 后原 JSON 锁保持 heartbeat/取消事实，不持锁调用模型。
    # 函数用途: 为本次已领取车道的请求预留一次观察，失败时不获得发送资格。
    def reserve(self) -> bool:
        context = self.context
        marker = {
            "schema": "gateway_model_selection_observation.v1", "request_id": context.request_id,
            "thread_id": self.thread_id, "claim_id": self.claim_id, "operation_id": self.operation_id,
            "execution_attempt_id": context.request["execution_attempt_id"],
            "status": "started", "adopted": False,
        }
        reserved = False

        # LLM: 同请求的既存标记不可覆盖，车道绑定只能来自原宿主事务；正文或客户端字段不授予资格。
        # 函数用途: 在原 JSON 更新锁内核对归属并留下唯一发送前事实。
        def update(current: dict) -> dict:
            nonlocal reserved
            expected = {"schema_version": "gateway_conversation_claim.v1", "request_id": context.request_id,
                        "thread_id": self.thread_id, "task_id": f"gateway:{context.request_id}"}
            if current.get("conversation_claim") != expected:
                raise ConversationPersistenceError("模型观察与本请求车道绑定不一致")
            if MODEL_OBSERVATION_KEY in current:
                return current
            reserved = True
            return {**current, MODEL_OBSERVATION_KEY: marker}

        saved = self._transition("reserve", update)
        if reserved:
            context.request[MODEL_OBSERVATION_KEY] = saved[MODEL_OBSERVATION_KEY]
        return reserved

    # LLM: 只合并同一次观察的宿主结构化结果；closing 可收口，不能覆盖后来 attempt 或再次发送。
    # 函数用途: 将建议编号和状态记在原请求里，不改线程模型、历史、运行绑定或正文。
    def finish(self, result: dict) -> None:
        # LLM: 回执由内部适配器构造；adopted 固定为 false，原始回复、配置、密钥不进入标记。
        # 函数用途: 核对原标记并完成本次观察，重复收口保留已有终态。
        def update(current: dict) -> dict:
            marker = current.get(MODEL_OBSERVATION_KEY)
            if (not isinstance(marker, dict) or marker.get("operation_id") != self.operation_id
                    or marker.get("claim_id") != self.claim_id or marker.get("status") != "started"):
                return current
            return {**current, MODEL_OBSERVATION_KEY: {**marker, **result, "adopted": False}}

        saved = self._transition("acknowledge", update)
        self.context.request[MODEL_OBSERVATION_KEY] = saved[MODEL_OBSERVATION_KEY]

    # LLM: 只供 observe 转后台执行后的完成回调（决策执行器的 worker 线程）调用：同 op/claim 的标记仍是 started（发起线程的
    #   finish 还没写）或 deferred 时才合并最终建议编号与状态，之后 finish 见状态已变就不再覆盖；其它终态或别的 attempt 不动。
    #   走原 active-turn 事务：回合已结束时原样抛 InterruptedError，由调用方放弃回写，不影响已结束的回合。
    #   同时更新内存副本（单键赋值），让同一请求里之后读内存的代码看到同一事实；请求收口读的是盘上文件，不靠内存副本。
    # 函数用途: 把后台完成的模型建议补记到原请求的观察标记，替换先写下的 deferred 状态。
    def complete_deferred(self, result: dict) -> None:
        # LLM: 原 JSON 锁内比较 op/claim/status；adopted 固定为 false，原始回复、配置、密钥不进入标记。
        # 函数用途: 在原请求里把 deferred 观察换成后台完成的结果。
        def update(current: dict) -> dict:
            marker = current.get(MODEL_OBSERVATION_KEY)
            if (not isinstance(marker, dict) or marker.get("operation_id") != self.operation_id
                    or marker.get("claim_id") != self.claim_id or marker.get("status") not in {"started", "deferred"}):
                return current
            return {**current, MODEL_OBSERVATION_KEY: {**marker, **result, "adopted": False}}

        saved = self._transition("acknowledge", update)
        self.context.request[MODEL_OBSERVATION_KEY] = saved[MODEL_OBSERVATION_KEY]

    # LLM: 仅原观察终态的同一建议可以更新采用投影；线程 CAS 才是模型选择权威，发送意图不能写成 HTTP 已接收。
    # 函数用途: 记录本请求候选保留或发送意图，终态后重试不覆盖既存事实。
    def record_adoption(self, result: dict) -> None:
        # LLM: 原 JSON 锁内比较 op/claim/status，旧请求或重复调用不能重新启用建议。
        # 函数用途: 在原请求中替换可采用建议的展示结果。
        def update(current: dict) -> dict:
            marker = current.get(MODEL_OBSERVATION_KEY)
            if (not isinstance(marker, dict) or marker.get("operation_id") != self.operation_id
                    or marker.get("claim_id") != self.claim_id or marker.get("status") != "observed"):
                return current
            return {**current, MODEL_OBSERVATION_KEY: {**marker, **result}}

        saved = self._transition("acknowledge", update)
        self.context.request[MODEL_OBSERVATION_KEY] = saved[MODEL_OBSERVATION_KEY]

    # LLM: 复用原 active-turn 准入及 JSON 原子写，准确 attempt 不可由观察结果替换。
    # 函数用途: 在原锁序内执行小型标记更新，锁内绝不准备候选或发网络请求。
    def _transition(self, phase: str, update):
        context = self.context
        transition = GatewayActiveTurnTransition(context.request_path, context.request_id,
                                                context.request["execution_attempt_id"])
        return transition(phase, lambda: update_json_file_atomic(context.request_path, update, require_existing=True))


# LLM: 只在本请求记录里追加能力推荐的结构化观测（码、版本、名称与计数，无模型正文），最多保留最近 8 条，不改任何已有键；
#   与模型观察同一 active-turn 事务和原子写，回合已终结时按原语义抛 InterruptedError；其它写盘异常只放弃这一条，不影响业务。
#   内存中的 request 同步更新，让同一请求里之后读内存副本的代码看到同一事实；已核实请求收口（terminalize）读盘上文件，
#   Gateway 没有用内存副本整体回写请求记录的路径。
# 函数用途: 把一次能力推荐（是否采用、为何保留、短名单与延迟名单）写进 Gateway 请求记录，供真实样本核对。
def record_capability_presentation_observation(context: object, observation: dict) -> None:
    from ..common.cancellation import ToolCancelled

    entry = dict(observation)

    # LLM: 只读写本键；非字典的旧值当作空列表重建，不影响其它字段。
    # 函数用途: 在原 JSON 更新锁内追加一条观测并截到上限。
    def update(current: dict) -> dict:
        block = current.get(CAPABILITY_OBSERVATION_KEY)
        entries = list(block.get("entries") or ()) if isinstance(block, dict) else []
        return {**current, CAPABILITY_OBSERVATION_KEY: {
            "schema": "gateway_capability_presentation_observation.v1",
            "entries": [*entries, entry][-_CAPABILITY_OBSERVATION_LIMIT_COUNT:],
        }}

    transition = GatewayActiveTurnTransition(context.request_path, context.request_id,
                                            context.request["execution_attempt_id"])
    try:
        saved = transition("acknowledge", lambda: update_json_file_atomic(context.request_path, update, require_existing=True))
    except (InterruptedError, ToolCancelled):
        raise
    except Exception:
        return
    context.request[CAPABILITY_OBSERVATION_KEY] = saved[CAPABILITY_OBSERVATION_KEY]


def gateway_lane_recovery_predecessor(request: dict, request_id: str) -> dict:
    """接续车道不接任未决工具。车道前任必须有原请求、原线程的独立重启见证。"""
    predecessor = gateway_runtime_recovery_predecessor(request, request_id)
    marker = request.get("active_turn_recovery")
    if not predecessor or "lane_predecessor" not in marker:
        return predecessor
    lane = marker["lane_predecessor"]
    dead_epoch = marker.get("dead_lease_epoch")
    if (not isinstance(lane, dict) or type(dead_epoch) is not int or type(lane.get("lease_epoch")) is not int
            or not 0 < lane["lease_epoch"] <= dead_epoch <= request["lease_epoch"]
            or not isinstance(lane.get("execution_attempt_id"), str) or not lane["execution_attempt_id"]
            or (lane["lease_epoch"] == dead_epoch) != (lane["execution_attempt_id"] == marker.get("dead_execution_attempt_id"))):
        return {}
    return lane


# LLM: Transport owns this persisted projection, RuntimeDB owns the identity. Validate request
# and transport-attempt provenance before passing any field to recovery or a resumed RunParams.
# 函数用途: 读取已绑定的执行身份，拒绝错请求、错代次或残缺凭据，不解析模型正文。
def gateway_runtime_recovery_predecessor(request: dict, request_id: str) -> dict:
    marker = request.get("active_turn_recovery")
    if (not isinstance(marker, dict) or marker.get("schema_version") != _ACTIVE_TURN_RECOVERY_SCHEMA
            or marker.get("request_id") != request_id):
        return {}
    predecessor = marker.get("runtime_predecessor")
    inherited = predecessor is not None
    if not inherited:
        predecessor = (marker.get("provider_pin_execution") if marker.get("cause") == "provider_transient_resume"
                       else {"execution_attempt_id": marker.get("dead_execution_attempt_id"),
                             "lease_epoch": marker.get("dead_lease_epoch")})
        if not isinstance(predecessor, dict) or predecessor.get("execution_attempt_id") != marker.get("dead_execution_attempt_id"):
            return {}
    current_epoch = request.get("lease_epoch")
    if (not isinstance(predecessor, dict) or not isinstance(predecessor.get("execution_attempt_id"), str)
            or not predecessor["execution_attempt_id"] or type(predecessor.get("lease_epoch")) is not int
            or type(current_epoch) is not int or not 0 < predecessor["lease_epoch"] <= current_epoch):
        return {}
    if inherited and (type(marker.get("dead_lease_epoch")) is not int
                      or not predecessor["lease_epoch"] < marker["dead_lease_epoch"] <= current_epoch
                      or predecessor["execution_attempt_id"] == marker.get("dead_execution_attempt_id")):
        return {}
    return {key: predecessor[key] for key in ("execution_attempt_id", "lease_epoch")}


def gateway_runtime_authority(request: dict, request_id: str) -> dict:
    binding = request.get("runtime_authority")
    if binding is None:
        return {}
    marker = request.get("active_turn_recovery")
    marker = marker if isinstance(marker, dict) else {}
    attempts = {str(request.get("execution_attempt_id") or "")}
    if (marker.get("schema_version") == _ACTIVE_TURN_RECOVERY_SCHEMA
            and marker.get("request_id") == request_id):
        attempts.add(str(marker.get("dead_execution_attempt_id") or ""))
    predecessor = gateway_runtime_recovery_predecessor(request, request_id)
    if predecessor:
        attempts.add(predecessor["execution_attempt_id"])
    valid = (
        isinstance(binding, dict)
        and binding.get("schema_version") == "gateway_runtime_authority.v1"
        and binding.get("request_id") == request_id
        and isinstance(binding.get("gateway_execution_attempt_id"), str)
        and binding.get("gateway_execution_attempt_id") in attempts - {""}
        and all(isinstance(binding.get(k), str) and binding[k].strip()
                for k in ("task_id", "run_id", "agent_run_id", "attempt_id"))
    )
    if not valid:
        raise ConversationPersistenceError("本轮执行绑定的请求或代次不匹配，已停止恢复")
    return binding


# LLM: Recovery authority is typed metadata written by the reconciler. The narrow legacy branch
# accepts the prior structured priority+timestamp pair so an in-flight request survives upgrade;
# arbitrary last_error text or user prompt content can never enable active-turn replay.
# 函数用途: 判断请求是否确为 Gateway 重排的同一回合，并兼容上一版已经排队的恢复请求。
def gateway_request_is_active_turn_recovery(request: object, request_id: str) -> bool:
    row = request if isinstance(request, dict) else {}
    marker = row.get("active_turn_recovery")
    if isinstance(marker, dict):
        return bool(
            str(marker.get("schema_version") or "").strip() == _ACTIVE_TURN_RECOVERY_SCHEMA
            and str(marker.get("request_id") or "").strip() == str(request_id or "").strip()
        )
    try:
        requeued_at = float(row.get("requeued_at") or 0)
    except (TypeError, ValueError):
        requeued_at = 0
    return str(row.get("priority") or "").strip().lower() == "recovery" and requeued_at > 0


# LLM: Write-ahead request binding precedes pinned claim acquisition; terminalization owns crash
# cleanup. Background child wake may take this lane only after the foreground yields or finishes.
#   网关前台请求都是用户提交（TUI/IM/HTTP 与 scale 转发，见 D4 台账），所以车道标 carries_user_input：排队和执行期间
#   后台 Goal 空片不计入熔断（C5/O4 用户消息先处理）；计数清零仍等用户消息写入会话后由 D4 的重置完成。
# 函数用途: 将原请求绑定到共用车道，重启后由原请求接续，不让后台先重复执行同一任务。
def _legacy_crash_predecessor_epoch(request, request_id, thread_id, store) -> int | None:
    from .daemon_metadata import process_identity_is_live
    from .recovery import GATEWAY_SAFE_RESTART_CAUSE

    recovery = request.get("active_turn_recovery")
    if (not isinstance(recovery, dict) or recovery.get("cause") not in (
            "gateway_restart", GATEWAY_SAFE_RESTART_CAUSE, "processing_lease_expired")
            or "dead_lease_epoch" in recovery or not request.get("runtime_authority")):
        return None
    try:
        authority = gateway_runtime_authority(request, request_id)
        old, read_error = store.claims.load_report(thread_id)
    except (ConversationPersistenceError, KeyError) as error:
        raise GatewayHistoryRecoveryProofUnavailable(
            "无法读取旧回合的原会话或运行身份；本次未再次调用模型。"
        ) from error
    binding = request.get("conversation_claim")
    identity = old.get("gateway_execution_identity")
    expected = {"schema_version": "gateway_conversation_claim.v1", "thread_id": thread_id,
                "task_id": f"gateway:{request_id}", "request_id": request_id}
    if (recovery.get("schema_version") != _ACTIVE_TURN_RECOVERY_SCHEMA or recovery.get("request_id") != request_id
            or binding != expected or read_error or old.get("schema_version") != "background_run_claim.v1"
            or old.get("status") != "running" or old.get("claim_scope_id") != thread_id or old.get("thread_id") != thread_id
            or old.get("task_id") != expected["task_id"] or old.get("recover_same_task_only") is not True
            or not isinstance(identity, dict) or identity.get("execution_attempt_id") != recovery.get("dead_execution_attempt_id")
            or identity.get("execution_attempt_id") != authority["gateway_execution_attempt_id"]
            or type(identity.get("lease_epoch")) is not int or type(request.get("lease_epoch")) is not int
            or not 0 < identity["lease_epoch"] < request["lease_epoch"]
            or process_identity_is_live(old.get("owner_process")) is not False):
        raise GatewayHistoryRecoveryProofUnavailable("旧回合缺少原会话执行代次或退出证明；未再次调用模型，请核对原请求后恢复。")
    return identity["lease_epoch"]


def gateway_conversation_execution_lane(context: request_context.GatewayAskRunContext, thread_id: str):
    """Serialize one thread's foreground and background model turns.

    会话运行时 reserves one ``active_turn`` before automatic idle work.  The
    conversation claim file adapts that invariant to my-agent's durable runtime.
    Foreground Gateway turns must own the same lane; otherwise a scheduled
    background wake can run the task concurrently and deliver a false completion
    while the foreground request is still changing files.
    """
    thread_id = str(thread_id or "").strip()
    # A fresh claim and its wait-start marker have one pre-acquisition commit point.
    # Keep the original independent timing write for legacy/recovery proofs and unbound asks.
    wait_started_at = time.time()
    if not thread_id or "active_turn_recovery" in context.request or "conversation_claim" in context.request:
        record_gateway_request_stage(context.request_path, context.request, "lock_wait_started_at", at=wait_started_at)
        wait_started_at = None
    if not thread_id:
        return nullcontext()
    agent = context.agent
    request_id = context.request_id
    store = agent.conversation_store
    legacy_dead_epoch = _legacy_crash_predecessor_epoch(context.request, request_id, thread_id, store)
    attempt_id = str(context.request.get("execution_attempt_id") or "").strip() or request_id
    GatewayTaskBindingWriter(
        context.request_path, request_id, context.request, attempt_id,
    ).bind_conversation_claim(thread_id, legacy_dead_epoch=legacy_dead_epoch, wait_started_at=wait_started_at)
    from .request_worker import (
        gateway_conversation_execution_identity,
        request_conversation_key,
        request_user_key,
    )

    execution_identity = gateway_conversation_execution_identity(context.request)
    config = getattr(agent, "config", None)
    ttl_seconds = max(1, int(getattr(config, "background_claim_ttl_seconds", 90) or 90))
    # 续约间隔只按 TTL 推导（约 1/3），不再读单独的心跳配置。
    interval_seconds = claim_heartbeat_interval_seconds(ttl_seconds=ttl_seconds)
    transition = GatewayActiveTurnTransition(context.request_path, request_id, attempt_id)
    expected_scope = request_user_key(context.request), request_conversation_key(context.request)
    announced = False

    def acquire(phase: str, operation) -> dict | None:
        nonlocal announced
        claim = _pinned_lane_acquire(transition, thread_id, execution_identity, phase, operation, expected_scope=expected_scope)
        if claim is None and not announced:
            # 车道没空、要等：先登记这次发言，正在做的闲置压缩随即让位。一次就拿到的随用户消息一起登记，同一个请求只算一次。
            store.threads.record_user_activity(thread_id, request_id=request_id)
            announced = True
        return claim

    return conversation_run_lane(
        ConversationRunLaneRequest(
            store=store,
            thread_id=thread_id,
            # This is an execution owner, not durable workspace identity.  Keeping
            # the ids distinct lets admission reject only a true second executor
            # while this foreground turn owns the shared lane.
            claim_task_id=f"gateway:{request_id}",
            reason=_GATEWAY_FOREGROUND_CLAIM_REASON,
            lease_seconds=ttl_seconds,
            heartbeat_interval_seconds=interval_seconds,
            interrupt_check=is_interrupted,
            runtime_facts={"execution_source": "gateway", "request_id": request_id},
            recover_same_task_only=True,
            acquire_transition=acquire,
            carries_user_input=True,
            wait_seconds=GATEWAY_CLAIM_WAIT_SECONDS,
            on_refused=partial(_gateway_lane_refused, context, thread_id),
            gateway_execution_identity=execution_identity,
        )
    )


# LLM: 领取仍在原请求 T 内经 GatewayActiveTurnTransition 核对精确代次；成功后才把会话钉给本请求（内存提示，
#   权威仍是 claim 文件），后继在本请求终态前只能留在 inbox，不占准入名额。
# 函数用途: 领取会话车道并在成功后登记会话钉住。
def _pinned_lane_acquire(transition, thread_id: str, expected_identity: dict, phase: str, operation,
                         *, expected_scope: tuple[str, str]):
    from .request_worker import (
        gateway_conversation_execution_identity,
        pin_gateway_conversation,
        request_conversation_key,
        request_user_key,
    )

    with transition.scope(phase) as fresh:
        if gateway_conversation_execution_identity(fresh) != expected_identity:
            raise InterruptedError("Gateway 执行车道的请求代次已变化。")
        predecessor = gateway_lane_recovery_predecessor(fresh, transition.request_id)
        binding = fresh.get("conversation_claim")
        outcome = fresh.get("execution_outcome")
        if (predecessor and not (isinstance(outcome, dict) and outcome.get("status") == "unknown")
                and (request_user_key(fresh), request_conversation_key(fresh)) == expected_scope
                and predecessor["lease_epoch"] < expected_identity["lease_epoch"]
                and predecessor["execution_attempt_id"] != expected_identity["execution_attempt_id"]
                and isinstance(binding, dict) and binding.get("schema_version") == "gateway_conversation_claim.v1"
                and binding.get("request_id") == transition.request_id
                and binding.get("task_id") == f"gateway:{transition.request_id}"
                and binding.get("thread_id") == thread_id):
            claim = operation(claim_transfer={
                "request_id": transition.request_id,
                "thread_id": thread_id,
                "predecessor": predecessor,
                "successor": expected_identity,
            })
        else:
            claim = operation()
        if claim is not None:
            pin_gateway_conversation(fresh, transition.request_id, thread_id=thread_id)
        return claim

# LLM: L01 被拒处理只认结构化持有者摘要（store_claims._refusal_summary）：
#   - 普通后台或本请求自己的旧 claim：返回 False，沿有截止的原等待；
#   - 另一条 Gateway 钉住请求仍在 inbox/processing、T 锁忙、状态不明或其车道仍存活：钉住原请求并让出（不占名额回队）；
#   - 原请求已在本队列终态（settled）或三处都不存在（missing），且持有者车道已不存活：在原请求 T 内按精确 claim_id
#     结束这份孤儿钉住（迟到的原执行续约/收尾因 claim_id/task 不符成为空操作），返回 True 让调用方立即重试领取。
# 函数用途: 处理前台车道领取被另一条 Gateway 钉住挡住的情形，只在有证据时关闭孤儿钉住。
def _gateway_lane_refused(context: request_context.GatewayAskRunContext, thread_id: str, holder: dict) -> bool:
    from .request_worker import (
        gateway_conversation_execution_identity,
        release_gateway_conversation_pin,
        request_conversation_key,
    )

    holder_task = str(holder.get("task_id") or "")
    holder_id = holder_task[len("gateway:"):] if holder_task.startswith("gateway:") else ""
    if (holder.get("status") != "running" or holder.get("recover_same_task_only") is not True
            or not holder_id or holder_id == context.request_id or Path(holder_id).name != holder_id):
        return False
    paths = gateway_paths_from_root(context.request_path.parent.parent.parent)
    holder_identity = holder.get("gateway_execution_identity")
    expected_pin = ({"expected_attempt_id": holder_identity["execution_attempt_id"],
                     "expected_lease_epoch": holder_identity["lease_epoch"]}
                    if isinstance(holder_identity, dict)
                    and isinstance(holder_identity.get("execution_attempt_id"), str)
                    and type(holder_identity.get("lease_epoch")) is int else None)
    try:
        with try_gateway_turn_transition(paths, holder_id) as acquired:
            state = _gateway_pin_holder_state(paths, holder_id) if acquired else "unknown"
            if state in {"settled", "missing"} and holder.get("holder_live") is not True:
                closed = context.agent.conversation_store.claims.finish({
                    "thread_id": thread_id,
                    "claim_id": str(holder.get("claim_id") or ""),
                    "expected_task_id": holder_task,
                    "expected_gateway_execution_identity": holder_identity,
                    "recover_same_task_only": True,
                    "status": "failed",
                    "error": {"type": "GatewayConversationPinOrphaned",
                              "message": f"original gateway request {state}: {holder_id}"},
                    "runtime_facts": {"execution_source": "gateway", "request_id": holder_id,
                                      "pin_closed_by": context.request_id, "pin_close_reason": state},
                }) is not None
                if closed:
                    if expected_pin is not None:
                        # 只借当前线程的调度键，释放身份来自持有者原 claim。
                        release_gateway_conversation_pin(context.request, holder_id, **expected_pin)
                    return True
            elif state == "active":
                for folder in (paths.processing, paths.inbox):
                    report = read_json_file_report(folder / f"{holder_id}.json", blocking=False)
                    fresh = report.payload
                    if (report.load_error is None and fresh.get("id") == holder_id
                            and request_conversation_key(fresh) == request_conversation_key(context.request)
                            and (expected_pin is None
                                 or gateway_conversation_execution_identity(fresh) == holder_identity)):
                        _project_current_holder_pin(context.agent.conversation_store, thread_id, holder, fresh)
                        raise ConversationLaneDeferred("conversation_pinned", holder_task_id=holder_task)
    except (OSError, DataCorruptionError):
        # 证据或收尾写不确定，由原请求继续对账。
        pass
    if expected_pin is not None:
        # T 忙时只借当前线程的调度键，持有者身份须在原 claim 锁内再次核对。
        _project_current_holder_pin(context.agent.conversation_store, thread_id, holder, context.request)
    raise ConversationLaneDeferred("conversation_pinned", holder_task_id=holder_task)


def _project_current_holder_pin(store, thread_id, holder, payload):
    from .request_worker import pin_gateway_conversation

    identity = holder.get("gateway_execution_identity")
    if identity is not None and (
        not isinstance(identity, dict) or not isinstance(identity.get("execution_attempt_id"), str)
        or type(identity.get("lease_epoch")) is not int
    ):
        return
    options = ({"execution_attempt_id": identity["execution_attempt_id"], "lease_epoch": identity["lease_epoch"]}
               if identity is not None else {})
    claim_path = store.storage.background_claim_path(thread_id)
    try:
        with try_locked_file_transition(claim_path, category=LockLevel.TASK_STORE) as acquired:
            if not acquired:
                return
            claim = store.claims.load(thread_id)
            if (claim.get("status") != "running" or claim.get("claim_id") != holder.get("claim_id")
                    or claim.get("gateway_execution_identity") != identity):
                return
            pin_gateway_conversation(
                payload, holder["task_id"][len("gateway:"):], thread_id=thread_id, replace=False, **options,
            )
    except (OSError, KeyError, DataCorruptionError):
        # 关闭、清理或读取异常均保留原调度决定，不重新发布未经核验的 pin。
        return


# LLM: 调用方持原请求 T；只 stat/读终态存在性，不读正文。终态判定异常（如终态未知）按 unknown 保守保留。
# 函数用途: 判断钉住持有的原 Gateway 请求是仍在队列（active）、已终态（settled）还是完全不存在（missing）。
def _gateway_pin_holder_state(paths, holder_id: str) -> str:
    name = f"{holder_id}.json"
    try:
        if gateway_record_exists(paths.inbox / name) or gateway_record_exists(paths.processing / name):
            return "active"
        return "settled" if gateway_terminal_exists(paths, name) else "missing"
    except (OSError, ValueError, DataCorruptionError):
        return "unknown"


# LLM: 只在仍存在且 request_id 一致的队列文件上原子更新 conversation_runtime，不覆盖租约或终态字段。
# 函数用途: 持久保存当前请求与任务目录的确切对应，失败由任务绑定调用方处理。
def persist_gateway_request_task_binding(
    request_path: Path,
    request_id: str,
    *,
    thread_id: str,
    task_id: str,
    task_path: str,
) -> bool:
    """Atomically bind one claimed request to the durable task it is executing."""
    expected_id = str(request_id or "").strip()
    selected_task_id = str(task_id or "").strip()
    selected_thread_id = str(thread_id or "").strip()
    if not expected_id or not selected_task_id or not selected_thread_id:
        return False
    updated = False

    # LLM: 在原 JSON 锁内检查记录身份后更新单一绑定；updated 只报告本次写入是否适用。
    # 函数用途: 保留同时写入的队列字段，不把其它请求记录误绑到当前任务。
    def updater(current: dict) -> dict:
        nonlocal updated
        current_id = str(current.get("id") or current.get("request_id") or request_path.stem)
        if current_id != expected_id:
            return current
        current["conversation_runtime"] = {
            "request_id": expected_id,
            "thread_id": selected_thread_id,
            "task_id": selected_task_id,
            "task_path": str(task_path or ""),
        }
        updated = True
        return current

    try:
        # 下一步个人库可以签发工具凭据。先把同代执行、模型等待已结束和任务目录一起落盘，
        # 否则重启看得见原子发布凭据，却没有这次请求的归属，不能核销已经发生的写入。
        gateway_root = gateway_paths_from_root(request_path.parent.parent.parent).root
        with kept_files.one_commit(gateway_root, durable=True):
            update_json_file_atomic(request_path, updater, require_existing=True)
    except (OSError, FileNotFoundError, TypeError):
        return False
    return updated


# LLM: Inline Compact/provider retries may rebuild RunParams, but only the exact request that
# durably published this thread/task binding may regain active-turn authority. A historical task id
# alone is insufficient because a later user turn or background wake can observe the same cwd.
# 函数用途: 判断当前请求是否仍是该会话任务的原执行回合，避免续跑丢权或新请求冒充旧回合。
def gateway_request_owns_active_task_turn(
    attrs: object,
    request: object,
    request_id: str,
) -> bool:
    selected = attrs if isinstance(attrs, dict) else {}
    row = request if isinstance(request, dict) else {}
    runtime = row.get("conversation_runtime")
    if not isinstance(runtime, dict):
        return False
    exact_request_id = str(request_id or "").strip()
    payload_request_id = str(row.get("id") or row.get("request_id") or "").strip()
    binding_request_id = str(runtime.get("request_id") or "").strip()
    if not exact_request_id:
        return False
    if payload_request_id and payload_request_id != exact_request_id:
        return False
    if binding_request_id and binding_request_id != exact_request_id:
        return False
    thread_id = str(selected.get("conversation_thread_id") or "").strip()
    task_id = str(selected.get("conversation_task_id") or "").strip()
    return bool(
        thread_id
        and task_id
        and str(runtime.get("thread_id") or "").strip() == thread_id
        and str(runtime.get("task_id") or "").strip() == task_id
    )


# LLM: A request-level task binding is written by the Gateway after promotion and survives retry
# or restart. Client prose and the thread's historical sticky pointer cannot manufacture it.
# 函数用途: 校验请求自身已经持久绑定的精确 thread/task 身份，供同一执行轮恢复目录。
def gateway_bound_request_task_id(
    request: object,
    *,
    request_id: str,
    thread_id: str,
) -> str:
    row = request if isinstance(request, dict) else {}
    runtime = row.get("conversation_runtime")
    if not isinstance(runtime, dict):
        return ""
    expected_request_id = str(request_id or "").strip()
    payload_request_id = str(row.get("id") or row.get("request_id") or "").strip()
    bound_request_id = str(runtime.get("request_id") or "").strip()
    if payload_request_id and expected_request_id and payload_request_id != expected_request_id:
        return ""
    if bound_request_id and expected_request_id and bound_request_id != expected_request_id:
        return ""
    if str(runtime.get("thread_id") or "").strip() != str(thread_id or "").strip():
        return ""
    return str(runtime.get("task_id") or "").strip()


# LLM: 精确请求的持久停止标记优先于模型或工具完成；恢复也须重读，不能从回复正文推断。
# 函数用途: 读取当前 processing 记录，判断这轮请求是否已被用户要求停止。
def gateway_cancel_requested(request_path: Path, request_id: str) -> bool:
    report = read_json_file_report(request_path, context="gateway.control.cancel.read")
    if report.load_error is not None or not report.payload:
        return False
    current_id = str(report.payload.get("id") or request_path.stem)
    return current_id == request_id and bool(report.payload.get("cancel_requested"))
