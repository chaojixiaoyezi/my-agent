# LLM: 会话间派活正常结束时的自动回报。判定只用结构化字段：
#   目标回合的 request id（来自 request.task_id）→ 在 SessionTaskStore 里按 conversation_request_id
#   找回它属于哪条任务 → 只在"当前不是终态"且"这次回合确实结束"时推进到 done/failed，并把
#   结构化结果（状态、产物 refs、摘要）作为一条来源明确的消息投回发送方的 guidance 队列。
#   幂等：状态机只允许 accepted → done|failed；委派终态只重放同task/status结果，guidance与wake共用原dedupe key。
#   普通回报仍是附加动作；IM委派回报失败由runtime保原执行wake待补账，typed来源错误原样传播。
# 模块用途: 把目标任务回合的正常结束变成发送方可见的结构化回报。
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from ..backends.bounded_call import BoundedCallExitUnconfirmedError
from ..common.owner_write_errors import ToolWriteContextUnavailable
from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred
from ..runtime_errors import DataCorruptionError
from .session_messaging import SESSION_TASK_STATUS_FIELD
from .session_tasks import (
    DELIVERY_ARTIFACT_DIAGNOSTICS_KEY,
    SESSION_TASK_DONE,
    SESSION_TASK_FAILED,
    SESSION_TASK_RESULT_ARTIFACTS_KEY,
    SESSION_TASK_TERMINAL_STATUSES,
    SessionTaskUpdate,
    public_delivery_artifact_diagnostics,
)

_observation_request_data = ContextVar('business_observation_request_data', default=None)

# 状态页只核验既有引用；单个登记簿最多读取 256 KiB，超限保留引用并报告部分覆盖。
_RESULT_REGISTRY_MAX_BYTES = 256 * 1024
# 同一观察请求的所有任务共享 4 MiB（包括超限检测的一个字节），避免大页读放大。
_RESULT_REGISTRY_TOTAL_MAX_BYTES = 4 * 1024 * 1024
# 解析对象与坏行诊断也限额，不能只限制raw字节后再生成成千上万错误对象。
_RESULT_REGISTRY_MAX_ROWS = 1024
# 同一观察请求跨所有任务共享的登记行读取总上限。
_RESULT_REGISTRY_TOTAL_MAX_ROWS = 16384
# 单个登记簿读取单次最多收集的坏行诊断条数。
_RESULT_REGISTRY_MAX_DIAGNOSTICS_COUNT = 8
# 同一观察请求跨所有任务共享的坏行诊断总条数上限。
_RESULT_REGISTRY_TOTAL_MAX_DIAGNOSTICS_COUNT = 32


@dataclass
class _ResultRegistryBudget:
    remaining: int = _RESULT_REGISTRY_TOTAL_MAX_BYTES
    remaining_rows: int = _RESULT_REGISTRY_TOTAL_MAX_ROWS
    remaining_diagnostics: int = _RESULT_REGISTRY_TOTAL_MAX_DIAGNOSTICS_COUNT
    exhausted_reason: str = ''

    def limits(self, max_bytes, max_rows, max_diagnostics):
        for exhausted, code in ((self.remaining <= 1, 'ARTIFACT_REGISTRY_READ_BUDGET_EXCEEDED'),
                (self.remaining_rows <= 1, 'ARTIFACT_REGISTRY_ROW_BUDGET_EXCEEDED'),
                (self.remaining_diagnostics <= 0, 'ARTIFACT_REGISTRY_DIAGNOSTIC_BUDGET_EXCEEDED')):
            if exhausted and not self.exhausted_reason:
                self.exhausted_reason = code
        if self.exhausted_reason:
            return None
        return (min(max_bytes, self.remaining - 1), min(max_rows, self.remaining_rows - 1),
                min(max_diagnostics, self.remaining_diagnostics))

    def observe(self, report):
        self.remaining_rows -= report.rows_read or int(bool(report.errors))
        self.remaining_diagnostics -= len(report.errors)

    def read(self, workspace):
        from ..artifacts.registry import latest_artifact_records_report

        limits = self.limits(_RESULT_REGISTRY_MAX_BYTES, _RESULT_REGISTRY_MAX_ROWS, _RESULT_REGISTRY_MAX_DIAGNOSTICS_COUNT)
        if limits is None:
            return None
        limit, rows, diagnostics = limits
        report = latest_artifact_records_report(workspace, max_bytes=limit, max_rows=rows, max_diagnostics=diagnostics)
        self.remaining -= report.bytes_read or (limit + 1 if report.errors else 0)
        self.observe(report)
        return report


@dataclass
class _ObservationRequestData:
    values: dict = field(default_factory=dict)
    registry_budget: _ResultRegistryBudget = field(default_factory=_ResultRegistryBudget)


# LLM: 只复用当前调用栈的数据，不保存actor或授权裁决；异常退出也必须丢弃。
# 函数用途: 为嵌套冻结调用和直接观察查询建立请求局部读缓存。
@contextmanager
def observation_request():
    if _observation_request_data.get() is not None:
        yield
        return
    token = _observation_request_data.set(_ObservationRequestData())
    try:
        yield
    finally:
        _observation_request_data.reset(token)


# LLM: None和读失败也在本请求复用；无作用域时不缓存，下一请求必须重新读事实。
# 函数用途: 在当前请求内复用一次规范读取。
def _observation_cached(key, read):
    request = _observation_request_data.get()
    if request is None:
        return read()
    cache = request.values
    if key not in cache:
        if len(cache) >= 1024:
            cache.pop(next(iter(cache)))
        try:
            cache[key] = True, read()
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as error:
            cache[key] = False, error
    succeeded, value = cache[key]
    if not succeeded:
        raise value
    return value


def _observation_thread(store, thread_id):
    return _observation_cached((store.threads, "record", thread_id), lambda: store.threads.require(thread_id))


def _valid_sha256_pin(value: object) -> str | None:
    if isinstance(value, str) and len(value) == 64:
        lowered = value.lower()
        if all(ch in '0123456789abcdef' for ch in lowered):
            return lowered
    return None


# LLM: 按父目录有界回溯最近的工作区产物登记簿，复用请求级只读缓存避免重复IO；无登记簿时不报错，有可读登记簿且当前记录缺失、损坏或sha256已变时如实报告漂移。
# 函数用途: 检测可读本地产物登记簿上当前记录是否已偏离任务终态冻结的sha256版本摘要。
def _result_source_link_root(task, store, owner_root, identifier):
    """精确TaskLink只印证同目标线程/Owner内的原登记根，不按同目录推任务归属。"""
    if store is None or owner_root is None or task is None or not identifier:
        return None

    def read():
        try:
            owner = Path(owner_root).resolve(strict=False)
            thread = _observation_thread(store, task.target_thread_id)
            sender = _observation_thread(store, task.sender_thread_id)
            if (not thread.owner_id or sender.owner_id != thread.owner_id
                    or any(Path(row.owner_home).resolve(strict=False) != owner for row in (thread, sender))):
                return None
            context = (getattr(task, 'metadata', None) or {}).get('business_context')
            if context is not None and (not isinstance(context, dict) or context.get('owner_id') != thread.owner_id):
                return None
            link, error = store.tasks.link_report(task.target_thread_id, identifier)
            if error or link is None or link.task_id != identifier or not link.task_path:
                return None
            actor = getattr(link, 'host_channel_actor', None)
            if actor is not None and (not isinstance(actor, dict) or actor.get('owner_id') != thread.owner_id):
                return None
            root = Path(link.task_path).resolve(strict=False)
            return root if root != owner and root.is_relative_to(owner) else None
        except (OSError, ValueError, TypeError, AttributeError, KeyError, sqlite3.Error,
                DataCorruptionError, RuntimeDatabaseDeferred):
            return None

    return _observation_cached((store.tasks, 'result_source_root', task.target_thread_id, identifier, str(owner_root)), read)


def _result_scope_ref(value):
    return value if (isinstance(value, str) and value and value == value.strip()
                     and len(value.encode('utf-8')) <= 128 and '/' not in value and '\\' not in value) else None


def _registry_pin_issue(path: str, artifact_id: str, pinned_sha: str, dir_cache: dict[str, Path | None],
                        registry_root: Path | None = None, *, task=None, store=None, owner_root=None,
                        source_task_id=None, source_run_id=None) -> str | None:
    from ..artifacts.registry import REGISTRY_RELATIVE_PATH

    candidate = Path(path)
    if not candidate.is_absolute():
        return 'RESULT_ARTIFACT_SOURCE_UNPROVEN'
    allowed_roots = {value for value in (getattr(task, 'task_id', None),
                                       getattr(task, 'conversation_request_id', None)) if _result_scope_ref(value)}
    if source_task_id is not None and source_task_id not in allowed_roots:
        return 'RESULT_ARTIFACT_SCOPE_MISMATCH'
    if source_run_id is not None and source_run_id not in allowed_roots and source_task_id is None:
        return 'RESULT_ARTIFACT_SOURCE_UNPROVEN'
    parent = str(candidate.parent)
    if registry_root is not None:
        workspace = registry_root
    elif parent in dir_cache:
        workspace = dir_cache[parent]
    else:
        workspace = None
        visited: list[str] = []
        for anc in list(candidate.parents)[:24]:
            anc_str = str(anc)
            if anc_str in dir_cache:
                workspace = dir_cache[anc_str]
                break
            visited.append(anc_str)
            if anc.parent == anc:
                break
            try:
                has_registry = os.path.lexists(anc / REGISTRY_RELATIVE_PATH)
            except OSError:
                has_registry = False
            if has_registry:
                workspace = anc
                break
        for anc_str in visited:
            dir_cache[anc_str] = workspace
    # 新收口保留原host registry的source IDs，child可读自己的canonical登记根。
    # task_id可以是宿主bind_turn的根run；不能把它强行改成SessionTask编号。
    if source_task_id is not None and source_run_id is not None:
        task_root = _result_source_link_root(task, store, owner_root, source_task_id)
        if task_root is None:
            return 'RESULT_ARTIFACT_SOURCE_UNPROVEN'
        run_root = _result_source_link_root(task, store, owner_root, source_run_id)
        if run_root is not None:
            if not run_root.is_relative_to(task_root):
                return 'RESULT_ARTIFACT_SCOPE_MISMATCH'
            workspace = run_root
        elif source_run_id in allowed_roots:
            workspace = task_root
        else:
            # 显式child身份必须有原TaskLink正向印证；根登记里的同名字符串不是运行证明。
            return 'RESULT_ARTIFACT_SOURCE_UNPROVEN'
    if workspace is None:
        return 'RESULT_ARTIFACT_SOURCE_UNPROVEN'
    budget = _observation_request_data.get().registry_budget
    report = _observation_cached(('bounded_result_registry', str(workspace)), lambda: budget.read(workspace))
    if report is None:
        return budget.exhausted_reason or 'ARTIFACT_REGISTRY_READ_BUDGET_EXCEEDED'
    for row in report.errors:
        code = row.get('error_code')
        if code in {'ARTIFACT_REGISTRY_READ_BUDGET_EXCEEDED', 'ARTIFACT_REGISTRY_ROW_BUDGET_EXCEEDED',
                    'ARTIFACT_REGISTRY_DIAGNOSTIC_BUDGET_EXCEEDED'}:
            return code
    if report.errors:
        return 'ARTIFACT_REGISTRY_UNREADABLE'
    record = report.records.get(artifact_id)
    if record is None:
        return ('ARTIFACT_REGISTRY_RECORD_UNAVAILABLE' if source_task_id is not None or source_run_id is not None
                else 'RESULT_ARTIFACT_SOURCE_UNPROVEN')
    if record.path != path:
        return 'RESULT_ARTIFACT_PIN_MISMATCH'
    if record.status != 'ready':
        return 'RESULT_ARTIFACT_NOT_READY'
    if str(record.sha256 or '').lower() != pinned_sha:
        return 'RESULT_ARTIFACT_PIN_MISMATCH'
    if ((source_task_id is not None and record.task_id != source_task_id)
            or (source_run_id is not None and record.run_id != source_run_id)):
        return 'RESULT_ARTIFACT_SCOPE_MISMATCH'
    # 旧四字段不丢ID：原登记task或root-run须能由原TaskLink/显式接单turn印证。
    identifier = record.task_id or record.run_id
    if identifier not in allowed_roots:
        return 'RESULT_ARTIFACT_SCOPE_MISMATCH' if identifier else 'RESULT_ARTIFACT_SOURCE_UNPROVEN'
    task_root = _result_source_link_root(task, store, owner_root, identifier)
    if task_root is None:
        return 'RESULT_ARTIFACT_SOURCE_UNPROVEN'
    if source_run_id is None and record.run_id and record.run_id not in allowed_roots:
        # 四字段旧快照未固定child run；目录相邻不能补造原执行归属。
        return 'RESULT_ARTIFACT_SOURCE_UNPROVEN'
    if workspace != task_root and (source_run_id is None or not workspace.is_relative_to(task_root)):
        return 'RESULT_ARTIFACT_SCOPE_MISMATCH'
    # 仅在原Owner内检查正规文件存在；不为状态页读取大产物或重算payload摘要。
    from ..common.nofollow_fs import regular_file_exists_beneath

    try:
        owner = Path(owner_root).resolve(strict=False)
        parts = candidate.relative_to(owner).parts
    except (ValueError, TypeError):
        return 'RESULT_ARTIFACT_BODY_UNAVAILABLE'
    if not regular_file_exists_beneath(owner, parts):
        return 'RESULT_ARTIFACT_BODY_UNAVAILABLE'
    return None


# LLM: 公开引用只给交付项自带的 owner 内产物登记 ID（最多前100个唯一ID，保持交付路径顺序），绝不回退为绝对路径、截断内部账本或补造 ID；
#   unresolved_count与omitted_count均不设人为上限100，任一为正、版本摘要未知或可读登记簿已发生sha256漂移均记 partial，绝不把漂移/未知冒充 complete。
# 函数用途: 把任务内部结果路径有界投影成公开 result_refs（<=100）与诚实覆盖说明；无结果时覆盖说明为 None。
def _task_artifact_registry_root(task, store, owner_root) -> tuple[Path | None, bool]:
    # 登记簿属于原运行工作区；缺失/坏link都不能借目录邻居替任务签完整。旧ID仍保留。
    if store is None or owner_root is None:
        return None, False
    try:
        link, error = store.tasks.link_report(task.target_thread_id, task.task_id)
        if error:
            return None, True
        if link is None:
            return None, True
        if not link.task_path:
            return None, True
        root = Path(link.task_path).resolve(strict=False)
        owner = Path(owner_root).resolve(strict=False)
        return (root, False) if root != owner and root.is_relative_to(owner) else (None, True)
    except (OSError, ValueError, TypeError, AttributeError):
        return None, True


@observation_request()
def public_result_refs(task, *, store=None, owner_root=None):
    diagnostics = public_delivery_artifact_diagnostics((task.metadata or {}).get(DELIVERY_ARTIFACT_DIAGNOSTICS_KEY))
    paths = task.result_refs
    if not paths:
        return [], ({'state': 'partial', 'unresolved_count': 0, 'omitted_count': 0, 'diagnostics': diagnostics}
                    if diagnostics else None)
    raw = (task.metadata or {}).get(SESSION_TASK_RESULT_ARTIFACTS_KEY)
    if raw is None:
        return [], {'state': 'legacy_unresolved', 'unresolved_count': len(paths), 'omitted_count': 0,
                    **({'diagnostics': diagnostics} if diagnostics else {})}
    if not isinstance(raw, list):
        return [], {'state': 'unreadable', 'unresolved_count': len(paths), 'omitted_count': 0,
                    **({'diagnostics': diagnostics} if diagnostics else {})}
    known: dict[str, set[str]] = {}
    pins: dict[tuple[str, str], set[str | None]] = {}
    sources, invalid_sources = {}, set()
    for item in raw:
        artifact = item.get('artifact_id') if isinstance(item, dict) else None
        if (isinstance(item, dict) and isinstance(item.get('path'), str) and isinstance(artifact, str)
                and 0 < len(artifact) <= 128 and len(artifact.encode('utf-8')) <= 128
                and '/' not in artifact and '\\' not in artifact):
            known.setdefault(item['path'], set()).add(artifact)
            key = (item['path'], artifact)
            pins.setdefault(key, set()).add(_valid_sha256_pin(item.get('sha256')))
            source = tuple(_result_scope_ref(item.get(field)) for field in ('task_id', 'run_id'))
            sources.setdefault(key, set()).add(source)
            if any(field in item and item[field] not in (None, '') and _result_scope_ref(item[field]) is None
                   for field in ('task_id', 'run_id')):
                invalid_sources.add(key)
    refs, seen, unresolved = [], set(), 0
    checked = set()
    budget_exceeded = set()
    source_issues = set()
    dir_cache: dict[str, Path | None] = {}
    registry_root, registry_unavailable = _task_artifact_registry_root(task, store, owner_root)
    pin_incomplete = registry_unavailable
    for path in paths:
        path = str(path)
        # 同一路径对应多个不同登记ID即身份不明：如实记未解析，不按元数据顺序挑选（G7-R1）；完全相同的重复项已由集合去重。
        ids = known.get(path, set())
        if len(ids) != 1:
            unresolved += 1
            continue
        artifact = next(iter(ids))
        if artifact not in seen:
            seen.add(artifact)
            if len(refs) < 100:
                refs.append(artifact)
        pin_set = pins.get((path, artifact), set())
        if registry_unavailable or len(pin_set) != 1 or None in pin_set:
            pin_incomplete = True
        elif (path, artifact) not in checked:
            if len(checked) >= 100:
                pin_incomplete = True
                continue
            checked.add((path, artifact))
            source_set = sources.get((path, artifact), set())
            if len(source_set) != 1 or (path, artifact) in invalid_sources:
                pin_incomplete = True
                source_issues.add('RESULT_ARTIFACT_SOURCE_UNPROVEN')
                continue
            source_task, source_run = next(iter(source_set))
            issue = _registry_pin_issue(path, artifact, next(iter(pin_set)), dir_cache, registry_root,
                task=task, store=store, owner_root=owner_root, source_task_id=source_task, source_run_id=source_run)
            if issue:
                pin_incomplete = True
                if issue in {'ARTIFACT_REGISTRY_READ_BUDGET_EXCEEDED', 'ARTIFACT_REGISTRY_ROW_BUDGET_EXCEEDED',
                             'ARTIFACT_REGISTRY_DIAGNOSTIC_BUDGET_EXCEEDED'}:
                    budget_exceeded.add(issue)
                if issue in {'RESULT_ARTIFACT_SOURCE_UNPROVEN', 'RESULT_ARTIFACT_SCOPE_MISMATCH',
                             'RESULT_ARTIFACT_NOT_READY', 'ARTIFACT_REGISTRY_UNREADABLE',
                             'RESULT_ARTIFACT_BODY_UNAVAILABLE', 'ARTIFACT_REGISTRY_RECORD_UNAVAILABLE'}:
                    source_issues.add(issue)
    # FLAG-7 B（MSG-029）：公开投影最多给前100个唯一ID（按交付路径稳定顺序），其余已解析ID计omitted_count；
    #   内部路径与映射完整保留；任一计数为正或版本摘要未知/漂移即记partial，不将未知或漂移混同为完整无遗漏。
    omitted = len(seen) - len(refs)
    state = 'partial' if (unresolved or omitted or pin_incomplete or diagnostics) else 'complete'
    coverage = {'state': state, 'unresolved_count': unresolved, 'omitted_count': omitted}
    for code in sorted(budget_exceeded):
        if len(diagnostics) >= 8:
            break
        diagnostics.append({'error_code': code, 'coverage': 'partial',
                            'stage': 'delivery_observation', 'effect_outcome': 'not_started',
                            'source_effect_outcome': 'unknown',
                            'next_action': '本次观察的登记读取或解析达到预算；未覆盖内容仍未知。请从原任务结果查看产物。'})
    for code in sorted(source_issues):
        if len(diagnostics) >= 8:
            break
        diagnostics.append({'error_code': code, 'coverage': 'partial', 'stage': 'delivery_observation',
            'effect_outcome': 'not_started', 'source_effect_outcome': 'unknown',
            'next_action': '保留原产物ID；请从原任务结果核验产物归属、状态和版本，未核清前不声明完整交付。'})
    if diagnostics:
        coverage['diagnostics'] = diagnostics
    return refs, coverage


# 回报正文只写结构化事实；来源用与取消通知相同的 session_task 标记，注入时按宿主事件呈现。
_RESULT_ORIGIN_KIND = "session_task"


# LLM: 同一task/status结果沿唯一旧键去重；纯公式不读账、不签权，producer和主sender复核共用。
# 函数用途: 保持原终态回报身份，重试不生成第二条guidance或wake。
def result_report_key(task):
    return f"session_task_result:{task.task_id}:{task.status}"


def _business_sender_receives_wakes(source: object) -> bool:
    """原通道会话主动接收旧任务回报，普通线程沿用 next_turn 投递。"""
    return bool(source.channel_bindings)

# LLM: 命中条件全部是结构化事实：任务记录里绑定的 request id 必须与本次回合一致，且任务尚未到终态。
#   同一回合只会有唯一一条任务记录（bind_turn 拒绝改绑），所以不会误报别的任务。
# 函数用途: 按准确回合找会话任务；显式终态读取仅供原委派结果补账，不复活执行。
def task_for_turn(agent: object, turn_id: str, *, include_terminal: bool = False) -> object | None:
    bound_turn = str(turn_id or "").strip()
    if not bound_turn:
        return None
    store = getattr(agent, "conversation_store", None)
    tasks = getattr(store, "session_tasks", None)
    if tasks is None:
        return None
    # 原生派活以canonical TaskID作turnID；先按精确主键读，不为每次结果补账扫描Owner历史。
    load = getattr(tasks, 'load', None)
    if callable(load):
        try:
            direct = load(bound_turn)
        except (OSError, ValueError, TypeError):
            return None
        if direct is not None and direct.conversation_request_id == bound_turn:
            if not include_terminal and direct.status in SESSION_TASK_TERMINAL_STATUSES:
                return None
            return direct
    try:
        loaded, load_errors = tasks.list_report(limit=0)
    except (OSError, ValueError, TypeError):
        return None
    if load_errors:
        # 读坏账时不猜归属：宁可不回报，也不把结果记到错的任务上。
        return None
    for task in loaded:
        if str(getattr(task, "conversation_request_id", "") or "").strip() != bound_turn:
            continue
        if not include_terminal and str(getattr(task, "status", "") or "") in SESSION_TASK_TERMINAL_STATUSES:
            continue
        return task
    return None


# LLM: 回合结果只承载结构化事实（成功与否 + 摘要 + 产物 refs），不含正文副本。
# 类用途: 保存一次回合结束时的结果，供任务终态与回报使用。
@dataclass(frozen=True)
class TaskTurnOutcome:
    ok: bool
    summary: str = ""
    result_refs: tuple[str, ...] = ()
    # 与 result_refs 同一批交付项的稳定身份（path/artifact_id/sha256/size_bytes）；公开投影用它，不用路径。
    result_artifacts: tuple[dict, ...] = ()
    delivery_artifact_diagnostics: tuple[dict, ...] = ()


# LLM: 只在任务已经绑到某个回合时才推进；status 只允许 done/failed（状态机保证 accepted → 二者之一）。
#   summary 与 result_refs 是结构化结果，正文不复制。
# 函数用途: 把一条会话任务按回合结果推进到终态。
def finish_task_for_turn(
    agent: object,
    turn_id: str,
    outcome: TaskTurnOutcome,
) -> object | None:
    task = task_for_turn(agent, turn_id)
    if task is None:
        return None
    tasks = agent.conversation_store.session_tasks
    # 仅已完成原TaskLink才可发表受管订单终态，避免等待片占用唯一结果回执。
    # 复用已解析的原任务，不额外扫描历史，也不由模型回复判断是否还有工作。
    if outcome.ok and isinstance((getattr(task, "metadata", None) or {}).get("business_context"), dict):
        link, error = agent.conversation_store.tasks.link_report(task.target_thread_id, task.task_id)
        if error is not None or link is None or link.status != "completed":
            return None
    target_status = SESSION_TASK_DONE if outcome.ok else SESSION_TASK_FAILED
    try:
        updated = tasks.advance(
            str(getattr(task, "task_id", "") or ""),
            SessionTaskUpdate(
                status=target_status,
                summary=str(outcome.summary or ""),
                result_refs=tuple(outcome.result_refs or ()),
                result_artifacts=tuple(outcome.result_artifacts or ()),
                delivery_artifact_diagnostics=tuple(outcome.delivery_artifact_diagnostics or ()),
            ),
        )
    except (OSError, ValueError, TypeError):
        return None
    return updated


# LLM: 回报是发送方可见的结构化消息：走 guidance 幂等入队，dedupe_key 用任务 id + 终态，
#   重复收口不会写第二条。投递失败不改变任务已到终态的事实（不回滚状态机）。metadata 带 SESSION_TASK_STATUS_FIELD：
#   认领判定靠它把回报和派活正文区分开（正文只许它自己的派活回合认领，回报发送方哪一回合都能认领），不能去掉。任务带宿主判定的
#   failure_code 时，metadata 记 session_task_failure_code（只在非空时出现，旧回报的 metadata 形状不变）。
# 函数用途: 把真实终态幂等回报原sender；IM委派补同key原wake，主sender模型发通知，重复补账不再记配对额度。
def report_task_result(agent: object, task: object) -> bool:
    task_id = str(getattr(task, "task_id", "") or "").strip()
    status = str(getattr(task, "status", "") or "").strip()
    sender = str(getattr(task, "sender_thread_id", "") or "").strip()
    if not task_id or not status or not sender:
        return False
    store = getattr(agent, "conversation_store", None)
    from .execution_threads import IM_TASK_EXECUTION_KEY, execution_origin_thread

    delegated = False
    threads = getattr(store, "threads", None)
    if threads is not None:
        target, error = threads.load_report(str(getattr(task, "target_thread_id", "") or ""))
        if error:
            return False
        if target is not None and IM_TASK_EXECUTION_KEY in target.metadata:
            try:
                source = execution_origin_thread(threads.require, target)
            except (ValueError, OSError, RuntimeError):
                return False
            if source.thread_id != sender:
                return False
            from .im_delegation_delivery import delegated_delivery_task

            canonical = delegated_delivery_task(agent, target.thread_id)
            if canonical != task or canonical.status not in {SESSION_TASK_DONE, SESSION_TASK_FAILED}:
                return False
            delegated = True
    guidance = getattr(store, "guidance", None)
    if guidance is None:
        return False
    # 业务上下文不代表来源线程可主动续跑；有真实接收路径时才沿委派同一 wake 形状与去重键唤醒。
    business = not delegated and isinstance((getattr(task, "metadata", None) or {}).get("business_context"), dict)
    summary = str(getattr(task, "summary", "") or "").strip()
    refs = tuple(str(item) for item in (getattr(task, "result_refs", ()) or ()))
    failure_code = str(getattr(task, "failure_code", "") or "").strip()
    lines = [
        f"你派出的任务 {task_id} 已结束：状态 {status}。",
    ]
    if failure_code:
        lines.append(f"宿主判定的失败原因码：{failure_code}")
        from .retired_business import LEGACY_ASSIGNMENT_EFFECT_UNKNOWN

        if failure_code == LEGACY_ASSIGNMENT_EFFECT_UNKNOWN:
            lines.append("旧任务效果待核实，系统未重做原任务。请核对已有结果后再决定是否继续。")
    if summary:
        lines.append(f"摘要：{summary}")
    if refs:
        lines.append("产物：" + "、".join(refs))
    lines.append("这条消息由宿主自动发出，是结构化结果，不是目标会话的原话。")
    dedupe_key = result_report_key(task)
    target_thread_id = str(getattr(task, "target_thread_id", "") or "")
    try:
        # 同一任务的检查、发布与计数沿原task责任门串行；只有本次新建了回报回执才计一次会话对额度，
        #   重放、并发重入与部分提交后的补账都不再计（回执是唯一权威，计数写失败只影响节流精度）。
        with _report_guard(store, target_thread_id, task_id, blocking=not delegated):
            return _publish_report(store, guidance, threads, task, sender, lines, dedupe_key,
                                   delegated=delegated, business=business, failure_code=failure_code)
    except (BoundedCallExitUnconfirmedError, ToolWriteContextUnavailable):
        raise
    except Exception:  # noqa: BLE001 - 普通失败由委派caller保原wake重试，非委派仍为附加报告。
        return False


# LLM: 原发布正文：guidance 幂等入队，按原规则补 wake；只在本次新建回执时计会话对额度。调用方已持准确 task 责任门。
# 函数用途: 发布一条终态结果回报并只为新发布计数，返回是否已发布或已在账。
def _publish_report(store, guidance, threads, task, sender, lines, dedupe_key, *, delegated, business, failure_code):
    task_id = str(getattr(task, "task_id", "") or "")
    status = str(getattr(task, "status", "") or "")
    previous = guidance.receipt(dedupe_key)
    guidance.append_once(
        {
            "target_type": "thread",
            "target_id": sender,
            "message": "\n".join(lines),
            "sender": str(getattr(task, "target_thread_id", "") or ""),
            "priority": "normal",
            "delivery": "next_turn",
            "metadata": {
                "origin_kind": _RESULT_ORIGIN_KIND,
                "origin_thread_id": str(getattr(task, "target_thread_id", "") or ""),
                "session_task_id": task_id,
                SESSION_TASK_STATUS_FIELD: status,
                **({"session_task_failure_code": failure_code} if failure_code else {}),
            },
        },
        dedupe_key=dedupe_key,
        **({"blocking": False} if delegated else {}),
    )
    if previous is None:
        _record_pair(store, task.target_thread_id, sender)
    if delegated or business:
        from .session_messaging import SESSION_MESSAGE_KEY_FIELD

        source = threads.require(sender)
        if delegated and source.status != "active":
            return False
    if (delegated or business) and source.status == "active" and (
        delegated or _business_sender_receives_wakes(source)
    ):
        store.wakes.raise_signal({
            "thread_id": sender, "urgency": "normal", "reason": "session_message",
            "summary": "收到原委派任务的终态结果", "dedupe_key": dedupe_key, "retain_handled": True,
            "metadata": {"origin_kind": "session_message", "origin_thread_id": task.target_thread_id,
                         SESSION_MESSAGE_KEY_FIELD: dedupe_key},
        }, blocking=False)
    return True


# LLM: 复用原 wake 账本的准确 task 责任门（同线程同身份可重入）；没有 wake 账本的旧/测试 Store 不加锁，仍走原幂等键。
# 函数用途: 串行化同一任务的回报检查、发布与计数。
def _report_guard(store, target_thread_id, task_id, *, blocking):
    from contextlib import nullcontext

    guard = getattr(getattr(store, "wakes", None), "task_responsibility_guard", None)
    if not callable(guard) or not target_thread_id or not task_id:
        return nullcontext()
    return guard(target_thread_id, task_id, blocking=blocking)


# LLM: 回报是宿主自动发出、不会被拒的消息，但必须占用每对会话配额，否则回报可以绕过限额。
#   计数写失败只影响节流精度，不影响回报已投递的事实。
# 函数用途: 把一条任务回报计入发送方与目标方之间的配额。
def _record_pair(store: object, sender_thread_id: str, target_thread_id: str) -> None:
    from .session_pair_rate import record_pair_message

    record_pair_message(store, sender_thread_id, target_thread_id)


# LLM: 一次收口只做"推进 + 回报"两件事，且只在真的推进了这条任务时回报。
#   已经是终态、不是会话任务回合、或读账失败都安静返回 None（不影响回合交付）。
# 函数用途: 在目标回合正常结束时推进会话任务并把结构化结果回报给发送方。
def close_out_turn(agent: object, turn_id: str, outcome: TaskTurnOutcome) -> object | None:
    updated = finish_task_for_turn(agent, turn_id, outcome)
    if updated is None:
        return None
    report_task_result(agent, updated)
    return updated


# LLM: 只读原终态/结果回执/同key wake完整发布，不将guidance consumed当业务再次执行资格；无新扫描或存储。
# 函数用途: 判断已结束委派是否只欠原sender回报，供原claim准入保留纯补账路径。
def delegated_result_report_pending(agent, thread_id, *, task_id=""):
    from .im_delegation_delivery import delegated_delivery_task

    task = delegated_delivery_task(agent, thread_id, task_id=task_id)
    if task is None or task.status not in {SESSION_TASK_DONE, SESSION_TASK_FAILED}:
        return False
    key = result_report_key(task)
    return (agent.conversation_store.guidance.receipt(key) is None
            or agent.conversation_store.wakes.delivery_receipt(task.sender_thread_id, key) not in {"pending", "handled"})


# LLM: canonical终态是唯一结果来源；只重放同task/status摘要与原refs，不调用模型、改状态、创建孩子或清P3。失败留原wake待下次claim。
# 函数用途: 在真实后台执行入口修终态后guidance/wake部分提交，返回原结果供内部留档。
def recover_delegated_result(agent, thread_id, *, task_id=""):
    from .background_execution import BackgroundCapacityDeferred, BackgroundExecutionResult
    from .im_delegation_delivery import delegated_delivery_task

    task = delegated_delivery_task(agent, thread_id, task_id=task_id)
    if task is None or task.status not in {SESSION_TASK_DONE, SESSION_TASK_FAILED}:
        return None
    if not report_task_result(agent, task):
        raise BackgroundCapacityDeferred('delegated_result_report_pending')
    return BackgroundExecutionResult(response=task.summary, tool_call_count=0, tool_success_count=0,
        material_progress_count=0, delivery_artifacts=(), message_tool_deliveries=(),
        operation_verification={}, assistant_commentaries=(), display_snapshot={},
        runtime_status="ok" if task.status == SESSION_TASK_DONE else "failed")


__all__ = [
    "TaskTurnOutcome",
    "close_out_turn",
    "finish_task_for_turn",
    "public_result_refs",
    "report_task_result",
    "task_for_turn",
]
