# LLM: manager组合原canonical服务；选择读口只优化复制，旧列表覆盖仍优先，创建和控制保留原owner guard。
# 模块用途: 组装子代理服务并转发实时按需列表，不另立状态快照或生命周期入口。
"""Subagent orchestration manager."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cached_property, partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from .coordination import (
    active_creation_root,
    subagent_creation_guard,
    subagent_root_creation_guard,
)
from .kernel import SubagentKernelMixin
from .manager_work_orders import (
    build_work_order_paths,
    ensure_work_order_files,
    validate_work_order,
    write_takeover_file,
)
from .models import (
    TAKEOVER_DISPOSITION_TAKEN_OVER,
    SubAgentCard,
    SubAgentTask,
    TakeoverRecord,
    TaskStatus,
    WorkOrderValidation,
    task_replacement_successor,
)
from .services.actions import SubAgentActionService
from .services.base import CreateRunParams, PreparedSubagentRun, SubAgentBaseService
from .services.board.service import SubAgentBoardService
from .services.budget import SubAgentBudgetService
from .services.capability_service import SubAgentCapabilityService
from .services.channel_probe import SubAgentChannelProbeService
from .services.dispatch import SubAgentDispatchService, SubAgentParentPlannerService
from .services.hierarchy.service import SubAgentHierarchyService
from .services.indexing import SubAgentIndexingService
from .services.indexing.records import LocalRecordParams
from .services.lifecycle import SubAgentLifecycleService
from .services.memory_candidates import SubAgentMemoryCandidateService
from .services.persistence import SubAgentPersistenceService
from .services.persistence.run_index import SubagentRunIndexUnavailable, request_scope_task_matches
from .services.persistence.service import SubAgentListRunsReport
from .services.runner_context_service import SubAgentRunnerContextService
from .services.runner_result_service import SubAgentRunnerResultService
from .services.takeover.run import SubAgentTakeoverRunService
from .utils import _new_id

if TYPE_CHECKING:
    from ..local_storage import LocalStore
    from ..path_access_policy import DelegableScope


@dataclass(frozen=True)
class SubAgentManagerInitParams:
    local_store: LocalStore | None = None
    # 协作账本依赖；为空时子代理仍按普通无协作上下文运行。
    collaboration_store: Any | None = None
    # 长期会话账本依赖；为空时只更新子代理树，不触发父代理后台唤醒。
    conversation_store: Any | None = None
    workspace_root: str | Path | None = None
    workspace_roots: list[str | Path] | None = None
    role_template_dirs: list[str | Path] | None = None
    # LLM: The owner CandidateService is injected by the composition root; a child manager cannot create another ledger.
    # 字段用途: 让子代理结果只投递到当前 owner 的统一 Memory 候选账本。
    candidate_service: object | None = None
    debug_trace_level: int = 0
    takeover_chain_max_depth: int = 0
    owner_id: str = ""
    owner_home_dir: str = ""
    # G4 补（3.txt G4-1）：显式执行模式。空 = 按 owner_home_dir 推断
    # （有 home → MANAGED；无 → LOCAL_UNMANAGED，兼容存量调用）。
    execution_mode: str = ""
    # 与工具循环同一把沙箱门:ShellTool.path_access_policy.owner_scope_root。
    # 验收机器执行(DONE 绑定)以它为准——effective_permissions.owner_home 是快照
    # 默认值,在无沙箱环境(如 SimpleAgent)也非空,会把验收误判成必须 bwrap。
    owner_scope_root: str = ""
    owner_policy_snapshot: dict[str, object] | Callable[[], dict[str, object]] | None = None

# LLM: 服务共享原owner/RuntimeDB/canonical；选择API每次委托新鲜扫描，协调锁仍只包短事务。
# 类用途: 提供子代理创建、执行和实时列表入口；恢复配置仅引用组合根读口，不复制配置或维护状态快照。
class SubAgentManager(SubagentKernelMixin):
    """Coordinate focused subagent services behind one manager."""

    def __init__(
        self,
        workspace,
        *,
        params: SubAgentManagerInitParams | None = None,
        local_store=None,
        collaboration_store=None,
        conversation_store=None,
        workspace_root=None,
        workspace_roots=None,
        role_template_dirs=None,
        candidate_service=None,
        debug_trace_level=0,
        takeover_chain_max_depth=0,
        owner_id="",
        owner_home_dir="",
        execution_mode="",
        owner_scope_root="",
        owner_policy_snapshot=None,
        collaboration_store_factory=None,
        defer_persistence=False,
    ):
        params = params or _init_params_from_kwargs(locals())
        _init_manager_state(self, workspace, params)
        if params.collaboration_store is None and collaboration_store_factory is not None:
            self._collaboration_store_factory = collaboration_store_factory
        else:
            self.collaboration_store = params.collaboration_store
        _attach_services(self, defer_persistence=defer_persistence)

    def _first_use(self, key, factory):
        # cached_property 在无 GIL 下允许并发进入。每项只由 setdefault 胜者建库、启动维护。
        candidate = Future()
        pending = vars(self).setdefault(key, candidate)
        if pending is candidate:
            try:
                value = factory()
            except BaseException as exc:
                vars(self).pop(key)
                pending.set_exception(exc)
                raise
            pending.set_result(value)
        return pending.result()

    @cached_property
    def collaboration_store(self):
        return self._first_use("_collaboration_build", self._collaboration_store_factory)

    @cached_property
    def persistence(self):
        return self._first_use("_persistence_build", partial(SubAgentPersistenceService, self))

    # LLM: 创建、换轮、插话预留和取消共用原 owner 文件锁；同线程嵌套复用，禁止锁内等待模型、启动探测或进程退出。
    # 函数用途: 返回子代理短事务边界，避免旧停止覆盖新执行轮或漏掉正在落盘的孩子。
    def creation_guard(self, *, blocking: bool = True):
        return subagent_creation_guard(self.workspace, blocking=blocking)

    def root_creation_guard(self, root_id: str, *, blocking: bool = True):
        return subagent_root_creation_guard(self.workspace, root_id, blocking=blocking)

    def log_local_record(
        self,
        *,
        params: LocalRecordParams | None = None,
        source_type: str = "",
        source_id: str = "",
        title: str = "",
        content: str = "",
        event_type: str = "",
        metadata: dict[str, object] | None = None,
    ):
        params = params or LocalRecordParams(
            source_type=source_type,
            source_id=source_id,
            title=title,
            content=content,
            event_type=event_type,
            metadata=metadata,
        )
        return self.indexing.log_local_record(params=params)

    def split(
        self,
        goal: str,
        count: int,
        *,
        allowed_tools: list[str] | None = None,
    ) -> list[SubAgentTask]:
        return self.base_service.split(
            goal,
            count,
            allowed_tools=allowed_tools,
        )

    # LLM: 原公开创建入口透传完整规范参数及可选的同一准备对象；身份复核、物化、权限和父链仍唯一归 base_service，不在 facade 重建任务。
    # 函数用途: 创建子代理，或提交宿主已只读准备的同一任务；职责短标题仍只用于展示。
    def create_run(
        self,
        *,
        params: CreateRunParams | None = None,
        prepared: PreparedSubagentRun | None = None,
        goal: str = "",
        thought: str = "",
        plan: list[str] | None = None,
        description: str = "",
        agent_name: str = "general",
        role: str = "general",
        parent_id: str = "",
        root_id: str = "",
        depth: int = 0,
        allowed_skills: list[str] | None = None,
        allowed_tools: list[str] | None = None,
        owner: str = "",
        supervisor: str = "",
        final_owner: str = "",
        acceptance_checks: list[str] | None = None,
        quality_contract: Any = None,
        context_manifest: Any = None,
        context_packs: Any = None,
        extra_write_roots: list[str] | None = None,
        attributes: dict[str, object] | None = None,
        parent_access_mode: str = "",
        parent_delegable_scope: DelegableScope | None = None,
    ) -> SubAgentTask:
        params = params or _create_run_params_from_kwargs(locals())
        return self.base_service.create_run(params=params, prepared=prepared)

    def record_takeover(
        self,
        run_id: str,
        *,
        take_over_by: str,
        reason: str,
        locked_files: list[str] | None = None,
    ):
        return self.base_service.record_takeover(
            run_id,
            take_over_by=take_over_by,
            reason=reason,
            locked_files=locked_files,
        )

    def create_takeover_run(self, params):
        return SubAgentTakeoverRunService(self).create(params)

    def load(self, run_id: str) -> SubAgentTask:
        return self.persistence.load(run_id)

    # LLM: 只读子代理记录回答“这个 run 是否已被接替、被谁接替”，口径与 services/base.record_takeover 的运行账收口条件相同；
    #   网关 /recover 按分层边界不能导入 subagents，只能经 owner_agent.subagents 调用本方法。实现见模块级 _taken_over_successor。
    # 函数用途: 返回接替这个子代理的 run_id；没被接替返回空串，记录读不到返回 None。
    def taken_over_successor(self, run_id: str) -> str | None:
        return _taken_over_successor(self, run_id)

    def list_runs(self) -> list[SubAgentTask]:
        return self.persistence.list_runs()

    def list_runs_report(self):
        return self.persistence.list_runs_report()

    # LLM: 摘要沿原持久化指纹逐文件复核，仅含不可变标量；不暴露可变任务或改变完整list_runs的隔离合同。
    # 函数用途: 让后台身份查询不必深拷贝每条历史子代理记录。
    def list_run_summaries(self):
        return self.persistence.list_run_summaries()

    # LLM: 轻摘要和逐条读取故障一起转交，调用方不能把错误当健康空集。
    # 函数用途: 返回实时子代理摘要及坏账信息。
    def list_run_summaries_report(self):
        return self.persistence.list_run_summaries_report()

    # LLM: 只转发原持久化选择扫描；回调只读私有任务，返回命中副本，不缓存跨阶段结果。
    # 函数用途: 为巡检返回满足条件的实时任务副本。
    def list_runs_selected(self, predicate: Callable[[SubAgentTask], bool] | None = None) -> list[SubAgentTask]:
        return self.persistence.list_runs_selected(predicate)

    # LLM: 结构化坏行仍由持久化扫描报告；不把load_errors改为列表异常或健康空结果。
    # 函数用途: 转发按条件读取的任务副本与全部加载错误。
    def list_runs_selected_report(self, predicate: Callable[[SubAgentTask], bool] | None = None) -> SubAgentListRunsReport:
        return self.persistence.list_runs_selected_report(predicate)

    # LLM: Exact-id batch reads delegate to the persistence cache and never treat the selection
    # index as lifecycle authority. Callers receive canonical task copies plus structured errors.
    # 函数用途: 按一组明确 run_id 批量读取子代理，供状态界面避免扫描全部历史任务。
    def list_runs_by_ids_report(self, run_ids):
        return self.persistence.list_runs_by_ids_report(run_ids)

    def list_recovery_runs_report(
        self,
        *,
        root_id: str = "",
        tolerate_pending: bool = False,
    ) -> SubAgentListRunsReport:
        """恢复与当前树查询共用原运行索引，不回退历史全扫。"""
        return self.persistence.list_recovery_runs_report(
            root_id=root_id,
            tolerate_pending=tolerate_pending,
        )

    def list_current_runs_report(self, *, statuses: tuple[str, ...] = (), thread_id: str = "",
                                 include_unbound_thread: bool = False,
                                 include_open_capabilities: bool = False,
                                 tolerate_pending: bool = False) -> SubAgentListRunsReport:
        return self.persistence.list_current_runs_report(
            statuses=statuses, thread_id=thread_id, include_unbound_thread=include_unbound_thread,
            include_open_capabilities=include_open_capabilities, tolerate_pending=tolerate_pending)

    # LLM: Root-scoped reads delegate to the persistence/index adapter and return canonical task
    # copies. Scheduler callers must not fall back to parsing goal text or display tree rows.
    # 函数用途: 精确读取某个根任务的子代理，供后台完成合批和续跑判断使用。
    def root_run_statuses(self, root_task_ids, *, limit: int):
        return self.persistence.root_run_statuses(root_task_ids, limit=limit)

    def list_runs_for_root_report(self, root_task_id):
        return self.persistence.list_runs_for_root_report(root_task_id)

    # LLM: Ordinary callers cannot reopen a recovery-closed run. Only an exact structured
    # same-run continuation or lifecycle repair may opt in; keep this flag narrow and never
    # infer it from text.
    # 函数用途: 保存子代理权威状态；默认保护终态，只有明确的同一任务续跑/纠错入口才允许重新运行。
    def save(
        self,
        task: SubAgentTask,
        *,
        allow_terminal_reactivation: bool = False,
    ) -> None:
        self.persistence.save(
            task,
            allow_terminal_reactivation=allow_terminal_reactivation,
        )

    # LLM: Critical lifecycle domains use persistence.mutate so reducers observe and commit one
    # exact canonical revision under the shared cross-process guard; callers must keep them short.
    # 函数用途: 原子修改一个子代理的最新权威状态，供授权、收口和控制事件避免并发丢更新。
    def mutate(
        self,
        run_id: str,
        reducer,
        *,
        expected_revision: int | None = None,
        defer_projection: bool | None = None,
    ) -> SubAgentTask:
        return self.persistence.mutate(
            run_id,
            reducer,
            expected_revision=expected_revision,
            defer_projection=defer_projection,
        )

    # LLM: Preserve the persistence service's boolean lease-fence result for session-pool loops.
    # 函数用途: 保存轻量 runner 心跳，并返回该旧执行轮是否仍允许继续刷新。
    def save_runner_session(
        self,
        run_id: str,
        session: dict[str, object],
        *,
        now: float,
    ) -> bool:
        """Write the runner lease fact without invoking a full task save."""

        return self.persistence.save_runner_session(run_id, session, now=now)

    def save_hierarchy_links(self, task: SubAgentTask) -> None:
        self.persistence.save(task, preserve_child_links=False)

    def stop_freeze_selection_scope(
        self,
        *,
        window: tuple[float, float] | None = None,
        extra_run_ids: Iterable[str] = (),
        preselected=None,
        preselected_roots: Iterable[str] = (),
        preselected_identity: tuple[int, int] | None = None,
    ):
        return stop_freeze_selection_scope(
            window=window,
            extra_run_ids=extra_run_ids,
            preselected=preselected,
            preselected_roots=preselected_roots,
            preselected_identity=preselected_identity,
        )

    def add_child(self, parent_id: str, child_id: str) -> None:
        try:
            parent = self.load(parent_id)
        except FileNotFoundError:
            return
        if child_id not in parent.child_ids:
            parent.child_ids.append(child_id)
            parent.updated_at = time.time()
            self.save(parent)

    def _build_work_order_paths(
        self,
        run_id: str,
        task_dir: str | Path | None = None,
        extra_write_roots: list[str] | None = None,
        *,
        parent_delegable_scope: DelegableScope | None = None,
    ) -> dict[str, object]:
        return build_work_order_paths(
            self, run_id, task_dir, extra_write_roots, parent_delegable_scope=parent_delegable_scope,
        )

    def _ensure_work_order_files(self, task: SubAgentTask) -> None:
        ensure_work_order_files(task)

    def _write_takeover_file(self, task: SubAgentTask, record: TakeoverRecord) -> None:
        write_takeover_file(task, record)

    def validate_work_order(self, run_id: str) -> WorkOrderValidation:
        return validate_work_order(self, run_id)

    def _new_id(self, prefix: str) -> str:
        return _new_id(prefix)


_DEFAULT_RUN_LIST_READERS = (
    ("list_runs", SubAgentManager.list_runs, SubAgentPersistenceService.list_runs),
    ("list_runs_report", SubAgentManager.list_runs_report, SubAgentPersistenceService.list_runs_report),
)


# LLM: 真实 manager 的热读先有界点修 pending；partial/错误仍向上传递，不降级为全历史扫描。
# 函数用途: 让派工调用方取得唯一运行索引，旧内存适配器仍使用其原协议。
def creation_run_index(manager, *, repair_under_creation_guard=True):
    if not isinstance(manager, SubAgentManager):
        return None
    # 根锁下只读取已提交快照。其它根可以正常落盘，维护不能在此反入项目排他锁。
    if not active_creation_root(manager.workspace):
        manager.persistence.prepare_run_index_for_read(repair_under_creation_guard=repair_under_creation_guard)
    return manager.persistence.run_index


_ReadResult = TypeVar("_ReadResult")


def read_after_pending_commit(read: Callable[[], _ReadResult]) -> _ReadResult:
    """请求只重读未结提交的索引快照。持锁、取消、到期或坏账仍交回原调用方。"""
    deadline = None
    while True:
        try:
            return read()
        except SubagentRunIndexUnavailable as exc:
            if not exc.pending_canonical_commit:
                raise
            from ..common.cancellation import raise_if_cancelled
            from ..concurrency.interrupt import wait_interruptibly
            from ..concurrency.lock_order import held_locks
            from ..concurrency.retry import retry_remaining_seconds
            from ..conversation.input_resource_retry import (
                INPUT_RESOURCE_RETRY_INTERVAL_SECONDS,
                input_resource_deadline,
            )
            from ..io.sqlite_pool import thread_holds_sqlite_transaction

            if held_locks() or thread_holds_sqlite_transaction():
                raise
            raise_if_cancelled()
            if deadline is None:
                deadline = input_resource_deadline()
                remaining = retry_remaining_seconds()
                if remaining is not None:
                    deadline = min(deadline, time.monotonic() + remaining)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            wait_interruptibly(min(remaining, INPUT_RESOURCE_RETRY_INTERVAL_SECONDS))
            raise_if_cancelled()
            if time.monotonic() >= deadline:
                raise


class _StopFreezeSelectionContext:
    """一次停止冻结扫描期间共享的窗口、宿主活跃执行身份及跨根唯一去重账本。"""

    __slots__ = (
        "window",
        "extra_run_ids",
        "seen_ids",
        "loaded_cache",
        "preselected",
        "preselected_roots",
        "preselected_identity",
    )

    def __init__(
        self,
        *,
        window: tuple[float, float] | None,
        extra_run_ids: frozenset[str],
        preselected=None,
        preselected_roots: frozenset[str] = frozenset(),
        preselected_identity: tuple[int, int] | None = None,
    ) -> None:
        self.window = window
        self.extra_run_ids = extra_run_ids
        self.seen_ids: set[str] = set()
        self.loaded_cache: dict[str, SubAgentTask] = {}
        self.preselected = preselected
        self.preselected_roots = preselected_roots
        self.preselected_identity = preselected_identity


_STOP_FREEZE_SELECTION: ContextVar[_StopFreezeSelectionContext | None] = ContextVar(
    "subagent_stop_freeze_selection",
    default=None,
)


def active_stop_freeze_selection() -> _StopFreezeSelectionContext | None:
    return _STOP_FREEZE_SELECTION.get()


@contextmanager
def stop_freeze_selection_scope(
    *,
    window: tuple[float, float] | None = None,
    extra_run_ids: Iterable[str] = (),
    preselected=None,
    preselected_roots: Iterable[str] = (),
    preselected_identity: tuple[int, int] | None = None,
) -> Iterator[_StopFreezeSelectionContext]:
    """在停止冻结期间启用未结执行责任索引选择；退出作用域后完全恢复原有全历史查询语义。"""
    ctx = _StopFreezeSelectionContext(
        window=window,
        extra_run_ids=frozenset(str(item).strip() for item in extra_run_ids if str(item).strip()),
        preselected=preselected,
        preselected_roots=frozenset(str(item).strip() for item in preselected_roots if str(item).strip()),
        preselected_identity=preselected_identity,
    )
    token = _STOP_FREEZE_SELECTION.set(ctx)
    try:
        yield ctx
    finally:
        _STOP_FREEZE_SELECTION.reset(token)


def stop_scope_runs(
    manager,
    scope_ids,
    request_key,
    epoch,
    *,
    window: tuple[float, float] | None,
    limit: int | None,
    extra_run_ids: Iterable[str] = (),
    already_counted: Iterable[str] = (),
    loaded_cache: dict[str, SubAgentTask] | None = None,
    preselected=None,
    preselected_roots: frozenset[str] = frozenset(),
    preselected_identity: tuple[int, int] | None = None,
):
    """停止冻结专用谱系选择：只读取未结/窗口相交/宿主占槽候选并复用同轮批选与缓存，绝不扫描年积历史或逐根重扫。"""
    if not isinstance(manager, SubAgentManager):
        return manager.list_runs()
    from ..conversation.authority import CONVERSATION_REQUEST_ID_ATTR

    scope_ids = {str(value).strip() for value in scope_ids if str(value).strip()}
    request_key = str(request_key or "").strip()
    root_key = request_key or next(iter(sorted(scope_ids)), "")
    if not root_key:
        return []
    if preselected is not None and root_key in preselected_roots:
        if preselected_identity is not None:
            manager.persistence._require_run_index_identity(preselected_identity)
        if root_key in getattr(preselected, "overflow_roots", ()):
            raise SubagentRunIndexUnavailable("停止范围内的未结子代理记录超过冻结清单上限")
        candidate_ids = preselected.by_root.get(root_key, ())
    else:
        identity = manager.persistence._run_index_identity()
        index = creation_run_index(manager, repair_under_creation_guard=False)
        selection = index.stop_candidate_ids(
            {root_key: (scope_ids, request_key, epoch)},
            window=window,
            limit=limit,
            extra_run_ids=extra_run_ids,
            already_counted=already_counted,
        )
        manager.persistence._require_run_index_identity(identity)
        candidate_ids = selection.by_root.get(root_key, ())
    if not candidate_ids:
        return []
    cache = loaded_cache if loaded_cache is not None else {}
    to_load = [run_id for run_id in candidate_ids if run_id not in cache]
    if to_load:
        report = manager.list_runs_by_ids_report(to_load)
        if report.load_errors:
            error = SubagentRunIndexUnavailable("subagent request index canonical rows unavailable")
            error.load_errors = report.load_errors
            raise error
        for task in report.runs:
            cache[task.id] = task
    runs: list[SubAgentTask] = []
    for run_id in candidate_ids:
        task = cache.get(run_id)
        if task is None:
            raise SubagentRunIndexUnavailable("subagent request index canonical rows unavailable")
        attrs = task.attributes if isinstance(task.attributes, dict) else {}
        lineage = {
            str(value or "").strip()
            for value in (task.id, task.root_id, task.parent_id, attrs.get("conversation_task_id"))
        }
        try:
            canonical_epoch = max(0, int(attrs.get("audit_run_epoch") or 0))
        except (TypeError, ValueError):
            canonical_epoch = None
        if (
            not (
                lineage & scope_ids
                or (request_key and str(attrs.get(CONVERSATION_REQUEST_ID_ATTR) or "").strip() == request_key)
            )
            or (epoch is not None and epoch != canonical_epoch)
        ):
            raise SubagentRunIndexUnavailable("subagent request index canonical relation changed")
        runs.append(task)
    return runs


# LLM: 正式 manager 复用唯一 prepare/索引接线；仅非 manager 适配器保留原列表协议。
# 函数用途: 为请求谱系按索引选择精确记录，并保留旧内存适配器的接口。
def request_scope_runs(manager, scope_ids, request_key, epoch, *, limit=None):
    if not isinstance(manager, SubAgentManager):
        return manager.list_runs()

    scope_ids = {str(value).strip() for value in scope_ids if str(value).strip()}
    request_key = str(request_key or "").strip()
    identity = manager.persistence._run_index_identity()
    index = creation_run_index(manager)
    run_ids = (read_after_pending_commit(partial(index.request_ids, scope_ids, request_key, epoch)) if limit is None
               else index.request_ids(scope_ids, request_key, epoch, limit=limit))
    manager.persistence._require_run_index_identity(identity)
    report = manager.list_runs_by_ids_report(run_ids)
    if report.load_errors:
        error = SubagentRunIndexUnavailable("subagent request index canonical rows unavailable")
        error.load_errors = report.load_errors
        raise error
    for task in report.runs:
        if not request_scope_task_matches(task, scope_ids, request_key, epoch):
            raise SubagentRunIndexUnavailable("subagent request index canonical relation changed")
    return report.runs


# LLM: 请求范围解析器唯一；容量只计活跃 SQL 索引，覆盖不全仍抛出不降级。
#   2.1：容量读只读已提交索引（未结提交按 active 保守计入），不在请求线程点修 pending、绝不新等创建锁。
#   L40：owner 级占用再加 owner 其它项目的活跃孩子与全部尚未发表的整批预留名额（无锁快照，裁决在 owner 短事务）。
# 函数用途: 读取创建容量，非持久化适配器仍按其原列表合同计算。
def creation_capacity_counts(agent, task_id):
    from .models import SUBAGENT_ENDED_STATUSES, task_status_in
    from .services.persistence.owner_capacity import owner_active_count
    from .services.persistence.run_index import request_selection

    manager = agent.subagents
    if isinstance(manager, SubAgentManager):
        selection = request_selection(agent, task_id) if task_id else ((), "", None)
        manager.persistence.prepare_run_index_for_read()
        owner_active, task_active = manager.persistence.run_index.active_counts(*selection)
        owner_count = owner_active_count(manager)
        return (owner_active if owner_count is None else owner_count), task_active
    runs = [run for run in manager.list_runs() if str(getattr(run, "id", "") or "").strip()
            and not task_status_in(getattr(run, "status", ""), SUBAGENT_ENDED_STATUSES)]
    related_ids = set(agent.subagent_run_ids_for_request(task_id)) if task_id else set()
    return len(runs), sum(str(getattr(run, "id", "") or "").strip() in related_ids for run in runs)


# LLM: 只对标准且旧读口未覆盖的manager提前筛选；实例/类替身仍沿原list_runs，异常不被吞掉。
# 函数用途: 为各巡检阶段选择实时任务，保留旧测试与业务适配器的列表合同。
def select_manager_runs(manager: Any, predicate: Callable[[Any], bool]) -> list[Any]:
    if isinstance(manager, SubAgentManager) and callable(getattr(manager, "list_runs_selected", None)):
        persistence = getattr(manager, "persistence", None)
        if all(
            name not in getattr(owner, "__dict__", {})
            and getattr(getattr(owner, name, None), "__func__", None) is expected
            for name, manager_reader, persistence_reader in _DEFAULT_RUN_LIST_READERS
            for owner, expected in ((manager, manager_reader), (persistence, persistence_reader))
        ):
            return manager.list_runs_selected(predicate)
    return [task for task in manager.list_runs() if predicate(task)]


def select_recovery_runs(manager: Any, predicate: Callable[[Any], bool] | None = None) -> list[Any]:
    """真实管理器只读索引候选；旧内存适配器保持其原读口。"""
    if not isinstance(manager, SubAgentManager):
        return select_manager_runs(manager, predicate or (lambda task: True))
    report = manager.list_recovery_runs_report()
    if report.load_errors:
        error = SubagentRunIndexUnavailable("subagent recovery canonical/index unavailable")
        error.load_errors = report.load_errors
        raise error
    return [task for task in report.runs if predicate is None or predicate(task)]


def select_current_runs(manager: Any, predicate: Callable[[Any], bool] | None = None, *,
                        statuses: tuple[str, ...] = (), thread_id: str = "",
                        include_unbound_thread: bool = False,
                        include_open_capabilities: bool = False) -> list[Any]:
    """状态/线程义务不能冒充 recovery 集；旧内存适配器只保留自己的列表协议。"""
    if not isinstance(manager, SubAgentManager):
        return select_manager_runs(manager, predicate or (lambda task: True))
    report = manager.list_current_runs_report(statuses=statuses, thread_id=thread_id,
        include_unbound_thread=include_unbound_thread, include_open_capabilities=include_open_capabilities)
    if report.load_errors:
        error = SubagentRunIndexUnavailable("subagent current canonical/index unavailable")
        error.load_errors = report.load_errors
        raise error
    return [task for task in report.runs if predicate is None or predicate(task)]


# LLM: 只有 status=TAKEN_OVER 且 task_replacement_successor 判为 taken_over 才算“已被接替”（已关闭来源只记 superseded_by 的不算）；
#   记录缺失、编号不合法或读坏时返回 None，调用方据此显示“接替情况未知”并跳过接替收口，不能猜测接替关系。只读。
#   改口径同步 test_turn_recovery_child_unknown.py。
# 函数用途: 读取子代理记录并给出接替者 run_id；SubAgentManager.taken_over_successor 的实现。
def _taken_over_successor(manager: SubAgentManager, run_id: str) -> str | None:
    try:
        task = manager.load(str(run_id or ""))
    except Exception:  # noqa: BLE001 记录缺失或读坏只影响接替展示与收口，调用方按“接替情况未知”处理
        return None
    if str(getattr(task, "status", "") or "").upper() != TaskStatus.TAKEN_OVER.value:
        return ""
    successor, disposition = task_replacement_successor(task)
    return successor if disposition == TAKEOVER_DISPOSITION_TAKEN_OVER else ""


def _init_params_from_kwargs(values: dict[str, object]) -> SubAgentManagerInitParams:
    return SubAgentManagerInitParams(
        local_store=values.get("local_store"),
        collaboration_store=values.get("collaboration_store"),
        conversation_store=values.get("conversation_store"),
        workspace_root=values.get("workspace_root"),
        workspace_roots=values.get("workspace_roots"),
        role_template_dirs=values.get("role_template_dirs"),
        candidate_service=values.get("candidate_service"),
        debug_trace_level=int(values.get("debug_trace_level") or 0),
        takeover_chain_max_depth=int(values.get("takeover_chain_max_depth") or 0),
        owner_id=str(values.get("owner_id") or ""),
        owner_home_dir=str(values.get("owner_home_dir") or ""),
        execution_mode=str(values.get("execution_mode") or ""),
        owner_scope_root=str(values.get("owner_scope_root") or ""),
        owner_policy_snapshot=values.get("owner_policy_snapshot"),
    )


def _create_run_params_from_kwargs(values: dict[str, object]) -> CreateRunParams:
    return CreateRunParams(
        goal=values.get("goal"),
        thought=values.get("thought"),
        plan=values.get("plan") or [],
        description=values.get("description"),
        agent_name=values.get("agent_name"),
        role=values.get("role"),
        parent_id=values.get("parent_id"),
        root_id=values.get("root_id"),
        depth=values.get("depth"),
        allowed_skills=values.get("allowed_skills"),
        allowed_tools=values.get("allowed_tools"),
        owner=values.get("owner"),
        supervisor=values.get("supervisor"),
        final_owner=values.get("final_owner"),
        acceptance_checks=values.get("acceptance_checks"),
        quality_contract=values.get("quality_contract"),
        context_manifest=values.get("context_manifest"),
        context_packs=values.get("context_packs"),
        extra_write_roots=values.get("extra_write_roots"),
        attributes=values.get("attributes"),
        parent_access_mode=values.get("parent_access_mode"),
        parent_delegable_scope=values.get("parent_delegable_scope"),
    )


# LLM: Learning and memory_gate services were removed; this adapter is the only subagent-to-Memory write seam.
# 函数用途: 装配子代理服务，并把 lesson/finding 统一接到 owner CandidateService。
def _attach_services(manager: SubAgentManager, *, defer_persistence=False) -> None:
    manager.lifecycle = SubAgentLifecycleService(manager)
    if not defer_persistence:
        manager.persistence = SubAgentPersistenceService(manager)
    manager.base_service = SubAgentBaseService(manager)
    manager.actions = SubAgentActionService(manager)
    manager.board = SubAgentBoardService(manager)
    manager.budget = SubAgentBudgetService(manager)
    manager.capability = SubAgentCapabilityService(manager)
    manager.channel_probe = SubAgentChannelProbeService(manager)
    manager.dispatch = SubAgentDispatchService(manager)
    manager.hierarchy = SubAgentHierarchyService(manager)
    manager.indexing = SubAgentIndexingService(manager)
    manager.memory_candidates = SubAgentMemoryCandidateService(manager)
    manager.parent_planner = SubAgentParentPlannerService(manager)
    manager.runner_context = SubAgentRunnerContextService(manager)
    manager.runner_result = SubAgentRunnerResultService(manager)


# LLM: 规范状态与owner权限沿原参数装配；恢复能力配置由组合根绑定原读口，独立旧调用用随包默认，禁止从工作区猜配置路径。
# 函数用途: 初始化原管理器依赖并预留唯一恢复配置读取依赖。
def _init_manager_state(manager: SubAgentManager, workspace: str | Path, params: SubAgentManagerInitParams) -> None:
    manager.workspace = Path(workspace)
    manager.workspace.mkdir(parents=True, exist_ok=True)
    manager.cards: dict[str, SubAgentCard] = {}
    manager.local_store = params.local_store
    manager.conversation_store = params.conversation_store
    manager.workspace_root = (
        Path(params.workspace_root).resolve()
        if params.workspace_root
        else manager.workspace.resolve().parent
    )
    manager.workspace_roots = _normalized_workspace_roots(manager.workspace_root, params.workspace_roots)
    manager.role_template_dirs = _normalized_template_dirs(manager.workspace_root, params.role_template_dirs)
    manager.candidate_service = params.candidate_service
    manager.debug_trace_level = _normalize_debug_trace_level(params.debug_trace_level)
    manager.takeover_chain_max_depth = max(0, int(params.takeover_chain_max_depth or 0))
    manager.recovery_capability_config = None
    _apply_owner_scope(manager, params)
    _attach_runtime_db(manager)


def _attach_runtime_db(manager: SubAgentManager) -> None:
    """R1 + G4 补（3.txt G4-1）：owner 权威 runtime.db 按显式模式挂载。

    ExecutionMode.MANAGED：必须完整权威链——owner_home_dir 缺失或
    RuntimeRepository 挂载失败 → 构造即抛（fail-closed，不延迟到调用
    点、不静默降级；旧实现的 OSError→None 是把「没找到 DB」当旁路）。
    ExecutionMode.LOCAL_UNMANAGED：显式选择本地非托管（纯文件层/投影），
    create_run 只写投影，不挂权威库。
    未显式传入 → 按有无 home 推断（兼容存量调用行为）。
    """
    from ..runtime_db.execution_mode import ExecutionMode, resolve_execution_mode
    from ..runtime_db.repository import RuntimeRepository
    from ..runtime_db.schema import runtime_db_path

    manager.runtime_db = None
    home = str(getattr(manager, "owner_home_dir", "") or "").strip()
    explicit = str(getattr(manager, "execution_mode", "") or "").strip()
    mode = resolve_execution_mode(explicit, has_home_dir=bool(home))
    manager.execution_mode = mode
    if mode is ExecutionMode.LOCAL_UNMANAGED:
        return  # 显式非托管：不建权威库（纯投影）。
    if not home:
        raise ValueError(
            "ExecutionMode.MANAGED 必须有 owner_home_dir（权威库挂载点）"
        )
    # MANAGED（显式或按 home 推断）：挂载失败即抛，绝不静默降级。
    manager.runtime_db = RuntimeRepository(runtime_db_path(home))


def _normalized_workspace_roots(primary: Path, roots: list[str | Path] | None) -> list[Path]:
    resolved: list[Path] = []
    for raw in [primary, *(roots or [])]:
        path = Path(raw).resolve()
        if path not in resolved:
            resolved.append(path)
    return resolved


def _normalized_template_dirs(primary: Path, dirs: list[str | Path] | None) -> list[Path]:
    raw_dirs = dirs if dirs else [primary / ".agent" / "subagents" / "roles"]
    resolved: list[Path] = []
    for raw in raw_dirs:
        path = Path(raw)
        if not path.is_absolute():
            path = primary / path
        path = path.resolve()
        if path not in resolved:
            resolved.append(path)
    return resolved


def _normalize_debug_trace_level(value: object) -> int:
    try:
        level = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, min(5, level))


def _apply_owner_scope(manager: SubAgentManager, params: SubAgentManagerInitParams) -> None:
    manager.owner_id = str(params.owner_id or "")
    manager.owner_home_dir = str(params.owner_home_dir or "")
    # G4 补 1：显式执行模式先落实例（_attach_runtime_db 从实例读），
    # 空字符串 = 未显式指定，由挂载逻辑按 home 推断。
    manager.execution_mode = str(params.execution_mode or "")
    manager.owner_scope_root = str(params.owner_scope_root or "")
    snapshot = params.owner_policy_snapshot
    manager.owner_policy_snapshot = snapshot if callable(snapshot) else dict(snapshot or {})
