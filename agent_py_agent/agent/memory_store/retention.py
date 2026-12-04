from __future__ import annotations

"""Memory v2 统一 retention Service 与旧 home 入口委托层。"""

# LLM: 所有 plan/apply 调用必须进入 MemoryRetentionService；旧 home-retention 只能作为同服务 CLI alias。
# 模块用途: 唯一typed保留服务；默认锁内原路径，可选callback仅逐写短门，长扫描仍门外。

import hashlib
import inspect
import json
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path, PurePath

from ..common.json_io import locked_json_path
from .candidate_ledger import candidate_records_directory
from .candidates import CandidateService
from .jsonl import JsonlMemory, MemoryRecord
from .retention_apply import execute_retention_plan, record_retention_report
from .retention_models import (
    MEMORY_RETENTION_POLICY_MISSING,
    RETENTION_PLAN_SCHEMA_VERSION,
    RETENTION_SCHEMA_VERSION,
    MemoryRetentionAction,
    MemoryRetentionError,
    MemoryRetentionPolicy,
    MemoryRetentionReport,
)
from .retention_scan import (
    _CANDIDATE_NODES_CURSOR_KEY,
    _load_policy,
    advance_candidate_node_maintenance,
    build_retention_plan,
    file_fingerprint,
    valid_fingerprint,
)
from .retention_scan_budget import RetentionScanBudget

# LLM: 这几类错误表示"读不懂策略/仓库本身"，此时不能动任何数据；其余错误都能定位到某棵子树并单独保护。
_POLICY_LEVEL_ERROR_CODES = frozenset({
    MEMORY_RETENTION_POLICY_MISSING,
    "MEMORY_RETENTION_POLICY_INVALID",
    "MEMORY_RETENTION_POLICY_UNREADABLE",
    "MEMORY_RETENTION_CANDIDATES_UNREADABLE",
})

_MISSING_ARG = object()


# LLM: 仅协商新增config/scan_budget选项；原now、提交门及指纹不删减，回调只执行一次，内部异常原样传播。
# 函数用途: 调用前按签名选择新旧维护回调的参数形状，不以执行失败触发重试。
def _call_retention_callback(
    callback,
    home=_MISSING_ARG,
    *,
    now=_MISSING_ARG,
    commit_transition=_MISSING_ARG,
    expected_policy_fingerprint=_MISSING_ARG,
    config=None,
    scan_budget=None,
):
    pos_args = () if home is _MISSING_ARG else (home,)
    kw_args = {}
    if now is not _MISSING_ARG:
        kw_args["now"] = now
    if commit_transition is not _MISSING_ARG:
        kw_args["commit_transition"] = commit_transition
    if expected_policy_fingerprint is not _MISSING_ARG:
        kw_args["expected_policy_fingerprint"] = expected_policy_fingerprint
    try:
        signature = inspect.signature(callback)
    except (TypeError, ValueError):
        # 无签名时保留现代合同的原失败，不通过执行探测或吞掉业务错误。
        if scan_budget is not None:
            kw_args["scan_budget"] = scan_budget
        return callback(*pos_args, config=config, **kw_args)
    parameters = signature.parameters
    variadic_keywords = any(value.kind == inspect.Parameter.VAR_KEYWORD for value in parameters.values())
    budget_parameter = parameters.get("scan_budget")
    if scan_budget is not None and (
        variadic_keywords
        or (
            budget_parameter is not None
            and budget_parameter.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        )
    ):
        kw_args["scan_budget"] = scan_budget
    configured = {**kw_args, "config": config}
    try:
        signature.bind(*pos_args, **configured)
    except TypeError:
        try:
            signature.bind(*pos_args, config, **kw_args)
        except TypeError:
            return callback(*pos_args, **kw_args)
        return callback(*pos_args, config, **kw_args)
    return callback(*pos_args, **configured)


# LLM: Service 持有 owner home、唯一 CandidateService 和可选 JsonlMemory；它不解析自然语言删除范围。
# 类用途: 为管理员 CLI 和 Gateway owner maintenance 提供同一 retention 计划/执行主链。
class MemoryRetentionService:
    # LLM: 构造器只登记原owner根、仓库与可选config；conversation roots仍由独立retention合同管理。
    # 函数用途: 初始化统一 Memory Retention 计划与执行服务。
    def __init__(
        self,
        *,
        home_paths: object,
        candidates: CandidateService,
        long_term: JsonlMemory | None = None,
        conversation_roots: tuple[str | Path, ...] = (),
        config: object = None,
    ) -> None:
        self.home = home_paths
        self.config = config
        self.candidates = candidates
        self.long_term = long_term
        self.conversation_roots = tuple(
            Path(path).expanduser().resolve(strict=False) for path in conversation_roots
        )

    # LLM: dry-run仍纯读取；可选预算和输入游标只交给scanner，不保存续点或修改调用方对象。
    # 函数用途: 返回当前 owner 的 retention 清理计划。
    def plan(self, *, now: datetime | None = None, scan_budget: RetentionScanBudget | None = None,
             scan_cursor: dict | None = None) -> MemoryRetentionReport:
        return build_retention_plan(
            home=self.home,
            candidates=self.candidates,
            conversation_roots=self.conversation_roots,
            now=_normalize_now(now),
            scan_budget=scan_budget,
            scan_cursor=scan_cursor,
            config=self.config,
        )

    # LLM: None保原锁内plan/apply；callback长扫描门外、逐写短提交；始终预算扫描并透传同config，续点仅在同锁或原提交门保存。
    #   apply 在 owner retention 锁内重新 plan。policy 级损坏仍整份拒绝（读不懂策略就不能动任何数据）；
    #   但单棵任务的 state 损坏只保护那一棵，不连累其他类别——否则生产上会被少数坏目录永久卡住（2026-09-28
    #   dev 裁定 R4）。隔离依据是错误路径与动作路径的前缀重叠，绝不按类别名或目录名放宽。
    #   返回的 errors 仍是执行期错误加扫描期错误（旧语义）；isolated_errors 单列被隔离的扫描期错误，整份拒绝时为空。
    # 函数用途: 应用当前时刻重新验证出的 retention 计划，坏的那一棵单独保护。
    def apply(self, *, now: datetime | None = None, commit_transition=None, expected_policy_fingerprint=None,
              scan_budget: bool = True) -> MemoryRetentionReport:
        current = _normalize_now(now)
        from . import retention_scan_budget as budgets

        lock_anchor = _retention_lock_anchor(self.home)
        if commit_transition is not None:
            from .retention_transition import RetentionPolicyChangedError, apply_with_transition

            plan = self.plan(now=current, scan_budget=_call_retention_callback(budgets.RetentionScanBudget.default, config=self.config),
                             scan_cursor=budgets.load_scan_cursor(self.home))
            if expected_policy_fingerprint is not None and plan.policy_fingerprint != expected_policy_fingerprint:
                raise RetentionPolicyChangedError("original_retention_source_changed_before_plan")
            report = apply_with_transition(self, plan, current, commit_transition, scan_cursor=plan.scan_cursor)
            directory = candidate_records_directory(Path(self.home.owner_memory_candidates_jsonl))
            # 目录已移除但游标仍有候选维护项时也进入一片，由它清掉游标项及其标记检查点。
            if not report.applied or (not directory.exists()
                                      and _CANDIDATE_NODES_CURSOR_KEY not in report.scan_cursor):
                return report

            def advance():
                with locked_json_path(lock_anchor):
                    if file_fingerprint(Path(self.home.owner_retention_json)) != report.policy_fingerprint:
                        raise RetentionPolicyChangedError("original_retention_policy_changed")
                    updated = self._advance_candidate_nodes(report, current)
                    budgets.save_scan_cursor(self.home, updated.scan_cursor)
                    return updated

            return commit_transition(advance)
        with locked_json_path(lock_anchor):
            plan = self.plan(now=current, scan_budget=_call_retention_callback(budgets.RetentionScanBudget.default, config=self.config),
                             scan_cursor=budgets.load_scan_cursor(self.home))
            if plan.legal_hold or _has_policy_level_error(plan.errors):
                stopped = MemoryRetentionReport(
                    applied=False,
                    actions=(),
                    errors=plan.errors,
                    legal_hold=plan.legal_hold,
                    policy_fingerprint=plan.policy_fingerprint,
                )
                record_retention_report(home=self.home, report=stopped, now=current)
                return stopped
            # 扫描期的路径级错误随可执行计划带进执行器，审计与回执都能看见"执行了、但隔离了 N 条"。
            executable = replace(_without_errored_subtrees(plan), isolated_errors=plan.errors)
            applied = execute_retention_plan(
                home=self.home,
                candidates=self.candidates,
                plan=executable,
                now=current,
                allowed_external_roots=self.conversation_roots,
                config=self.config,
            )
            applied = replace(applied, scan_partial=plan.scan_partial or applied.scan_partial)
            # 与过渡分支同一进入条件：没有候选节点目录、游标也无候选维护项时不建维护片预算。
            directory = candidate_records_directory(Path(self.home.owner_memory_candidates_jsonl))
            if directory.exists() or _CANDIDATE_NODES_CURSOR_KEY in applied.scan_cursor:
                applied = self._advance_candidate_nodes(applied, current)
            budgets.save_scan_cursor(self.home, applied.scan_cursor)
            # 执行期错误 + 被隔离保护的扫描错误一起回执：执行过什么、还护着什么，都要看得见。
            if plan.errors and applied.errors != plan.errors:
                return replace(applied, errors=(*applied.errors, *plan.errors))
            return applied

    def _advance_candidate_nodes(self, report, now):
        cursor, partial, errors = advance_candidate_node_maintenance(
            self.home, now=now, config=self.config, scan_cursor=report.scan_cursor,
        )
        return replace(report, scan_cursor=cursor, scan_partial=report.scan_partial or partial,
                       errors=(*report.errors, *errors))

    # LLM: 正式长期记忆删除只按稳定 entry_id/version 调 JsonlMemory 权威链；不得重写 ConversationStore。
    # 函数用途: 硬删除一条正式长期记忆并触发正文、索引、候选 redaction、tombstone 和 ops 清理。
    def hard_delete_long_term(
        self,
        entry_id: str,
        *,
        expected_version: int,
        source: str = "memory-retention-admin",
    ) -> MemoryRecord:
        if self.long_term is None:
            raise RuntimeError("long-term repository is required for hard delete")
        target = str(entry_id or "").strip()
        if not target:
            raise ValueError("entry_id is required")
        return self.long_term.remove(
            target,
            source=str(source or "memory-retention-admin"),
            expected_version=int(expected_version),
        )


# LLM: 旧函数名只委托唯一 v2 Service，不保留旧 policy key、scanner 或 executor；有 config 时透传，
#   同一 owner 配置下 dry-run 与 apply 对后台提取开关的判断一致。
# 函数用途: 兼容现有 home doctor/maintenance 的 dry-run 调用。
def plan_owner_retention(
    home: object,
    *,
    now: datetime | None = None,
    config: object = None,
) -> MemoryRetentionReport:
    service = MemoryRetentionService(
        home_paths=home,
        candidates=CandidateService(home.owner_memory_candidates_jsonl),
        config=config,
    )
    return service.plan(now=now)


# LLM: 仍委托唯一v2 Service并透传可选config；始终预算扫描并在原锁/提交门保存续点，旧scan_budget关键字不再选择慢路。
# LLM: 协调路径只运输本次原短门；候选目录/锁出生走已有C写叶，扫描与flock仍门外，嵌套写复用同一活窗口。
# LLM: W的私有维护仍消费原请求短门；有callback不等于C，不借全局写scope绕过worker拒绝门。
# 函数用途: 兼容 Gateway owner maintenance 和旧 home-retention CLI。
def apply_owner_retention(
    home: object,
    *,
    now: datetime | None = None,
    scan_budget: bool = True,
    config: object = None,
) -> MemoryRetentionReport:
    candidates = CandidateService(home.owner_memory_candidates_jsonl)
    service = MemoryRetentionService(home_paths=home, candidates=candidates, config=config)
    return service.apply(now=now, scan_budget=scan_budget)


def _retention_lock_anchor(home):
    return Path(home.owner_trash_dir) / ".memory-retention-v2"


def continue_candidate_node_retention(home, *, now, config, policy_fingerprint) -> dict:
    """使用原留存锁及候选权威续点推进一片，挂起的引用投影不参与。"""
    from .retention_scan_budget import load_scan_cursor, save_scan_cursor

    policy_path = Path(home.owner_retention_json)
    with ExitStack() as stack:
        try:
            stack.enter_context(locked_json_path(_retention_lock_anchor(home), blocking=False))
        except BlockingIOError:
            return {"pending": True, "deferred_reason": "retention_lock_busy"}
        policy, error = _load_policy(policy_path)
        if (error is not None or policy is None or policy.legal_hold or not policy.maintenance_enabled
                or not valid_fingerprint(policy_fingerprint) or file_fingerprint(policy_path) != policy_fingerprint):
            return {"pending": True, "deferred_reason": "retention_policy_changed"}
        cursor = load_scan_cursor(home)
        pending = cursor.get(_CANDIDATE_NODES_CURSOR_KEY)
        if not isinstance(pending, dict):
            return {"pending": True, "deferred_reason": "candidate_cursor_unavailable"}
        if pending.get("status") == "complete":
            return {"pending": False}
        if pending.get("status") not in ("partial", "cleanup"):
            return {"pending": True, "deferred_reason": "candidate_cursor_unavailable"}
        updated, partial, errors = advance_candidate_node_maintenance(
            home, now=now, config=config, scan_cursor=cursor,
        )
        if updated != cursor:
            save_scan_cursor(home, updated)
        checkpoint = json.dumps(updated.get(_CANDIDATE_NODES_CURSOR_KEY), sort_keys=True, separators=(",", ":"))
        return {
            "pending": partial,
            "progress": hashlib.sha256(checkpoint.encode("utf-8")).hexdigest(),
            "errors": [error.error_code for error in errors],
        }


# LLM: naive datetime 仅供测试并按 UTC 解释，避免本地时区让保留 cutoff 漂移。
# 函数用途: 规范 plan/apply 共用当前时间。
def _normalize_now(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


# LLM: 只有"读不懂策略本身"才是整份拒绝的理由；单棵任务的坏状态属于可隔离错误。
# 函数用途: 判断错误列表里是否存在策略级（非单棵子树）错误。
def _has_policy_level_error(errors: tuple[MemoryRetentionError, ...]) -> bool:
    return any(error.error_code in _POLICY_LEVEL_ERROR_CODES for error in errors)


# LLM: 仅按路径祖先/后代重叠隔离；replace保留预算游标等报告事实，不按类别放宽保护，
#   也不因为某个类别有错就整类跳过。
#   定位说明（dev 2026-09-29）：这是**纵深防御**——三类扫描在读不懂父任务 state.json 时都整棵跳过，
#   合法输入构造不出"坏子树里带动作"的计划（见 test_unreadable_task_root_yields_no_actions_underneath）。
#   目前只比较 action.path，不比较 action.related_paths；后者不含任务根，所以暂时没有漏洞，
#   将来若有动作把任务根放进 related_paths，这里要一并纳入。
#   性能（dev 2026-09-29 第 1 条）：不能对每一对「动作 × 错误」现场构造 Path——生产 8161 条动作、
#   355 条错误时那会慢约 500 倍，而且跑在持 retention 锁的 Gateway 线程里。这里改成：
#   每条路径只解析一次，错误路径及其全部祖先进集合，动作只做两次 O(深度) 查表。
# 函数用途: 去掉与任一错误路径重叠的动作，返回可安全执行的计划。
def _without_errored_subtrees(plan: MemoryRetentionReport) -> MemoryRetentionReport:
    if not plan.errors:
        return plan
    # dev 2026-09-29 第 7 条：error_self 必须逐条解析后再取并集——_path_keys 只接受**单条**路径；
    # 之前把生成器直接传进来，str(generator) 得到 "<generator object ...>"，集合里永远只有一个
    # 垃圾字符串，于是下面「错误是动作的祖先」那一半判断恒不命中（隔离的一个方向是死的）。
    error_self = frozenset().union(*(_path_keys(error.path) for error in plan.errors))
    error_with_ancestors = _path_and_ancestor_keys(error.path for error in plan.errors)
    # 错误路径都没有定位信息（空串）时两个集合都为空，逐条判断本来也不会剔除任何动作，所以
    # 这个提前返回只是快速路径、不改变语义（test_errors_without_paths_do_not_drop_actions 守着）。
    if not error_self:
        return plan
    # 单向判：错误是动作的祖先（错误的自身落在「动作+其祖先」里），或动作是错误的祖先
    # （动作的自身落在「错误+其祖先」里）。不能两边都取祖先集合求交——那会命中公共祖先，
    # 把兄弟目录误判成同一棵树。
    kept = tuple(
        action for action in plan.actions
        if not (_path_and_ancestor_keys((action.path,)) & error_self)
        and not (_path_keys(action.path) & error_with_ancestors)
    )
    if len(kept) == len(plan.actions):
        return plan
    return replace(plan, applied=False, actions=kept)


# LLM: 本平台的 Path 只理解本平台分隔符（POSIX 上 "C:\tasks\a" 是单个文件名），所以默认用
#   PurePath 语义；需要按 Windows 语义判定时由调用方显式注入 PureWindowsPath（dev 2026-09-29）。
#   这样既保留跨平台正确性，又不会在每次比较时多跑一遍另一套语义造成"文件名里的合法反斜杠被当分隔符"。
_PATH_FLAVOUR = PurePath


# LLM: 把一条路径归一成字符串键（相对分隔符差异用本平台语义消解）；拿不出路径语义时退化成原文。
# 函数用途: 把路径转成可用于集合比较的稳定字符串键。
def _path_keys(path: object, flavour: type | None = None) -> frozenset[str]:
    make = flavour or _PATH_FLAVOUR
    text = str(path or "")
    if not text:
        return frozenset()
    try:
        return frozenset({str(make(text))})
    except (TypeError, ValueError):
        return frozenset({text})


# LLM: 一条路径的键，加上它全部祖先的键——用于「错误路径是动作的祖先」方向。
# 函数用途: 返回一条路径及其全部祖先的字符串键集合。
def _path_and_ancestor_keys(paths, flavour: type | None = None) -> frozenset[str]:
    make = flavour or _PATH_FLAVOUR
    keys: set[str] = set()
    for path in paths:
        text = str(path or "")
        if not text:
            continue
        try:
            resolved = make(text)
        except (TypeError, ValueError):
            keys.add(text)
            continue
        keys.add(str(resolved))
        keys.update(str(parent) for parent in resolved.parents)
    return frozenset(keys)


# LLM: 保留这个语义函数供测试与单点判定使用；内部实现已改为集合查表，不再逐对构造 Path。
# 函数用途: 判断两条路径是否处于同一棵目录树。
def _path_overlaps(left: str, right: str, flavour: type | None = None) -> bool:
    make = flavour or _PATH_FLAVOUR
    if str(left) == str(right):
        return True
    return bool(_path_and_ancestor_keys((left,), make) & _path_keys(right, make)) or bool(
        _path_and_ancestor_keys((right,), make) & _path_keys(left, make)
    )


OwnerRetentionPlan = MemoryRetentionReport
RetentionAction = MemoryRetentionAction

__all__ = [
    "RETENTION_PLAN_SCHEMA_VERSION",
    "RETENTION_SCHEMA_VERSION",
    "MemoryRetentionAction",
    "MemoryRetentionError",
    "MemoryRetentionPolicy",
    "MemoryRetentionReport",
    "MemoryRetentionService",
    "OwnerRetentionPlan",
    "RetentionAction",
    "apply_owner_retention",
    "plan_owner_retention",
]
