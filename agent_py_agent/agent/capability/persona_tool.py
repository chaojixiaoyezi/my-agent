# LLM: update_persona提供USER/SOUL原有编辑与AGENTS只读；AGENTS写入只能经当前用户 /agents 预览确认，
#   这三件每轮整文件注入系统上下文、真正塑造每次交互。区别于 remember(记"需要时才想起"的具体事实/事件到
#   长期记忆,按相关性召回)。用户表达"以后叫我X/我是做Y的/你说话别太正式"这类长期设定时用本工具,不用 remember。
#   写入前 scan_memory_content 注入扫描(人格文件每轮注入=注入长效面)；首次写入保留 version 0 修改前基线。
#   改动时同步 tests/test_persona_tool.py。
# 模块用途: 提供按owner隔离的人格操作；不可信外部/自动来源仅能查看，写入中断仍保留未知副作用。
from __future__ import annotations

import copy
import json
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..memory_store.security import scan_memory_content
from ..runtime_errors import compact_error_message
from ..tooling.models import (
    ApprovalPolicy,
    BaseTool,
    EffectResolverPolicy,
    IdempotencyPolicy,
    ResourceScopePolicy,
    ToolHandlerOutcome,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
    os_error_outcome,
)
from ..user_space.group_authorization import GroupAuthorizationError
from ..user_space.owner_quota import OwnerQuotaExceeded, OwnerQuotaUnavailable
from .persona_repository import (
    PersonaBatchMutationRequest,
    PersonaConflictError,
    PersonaEntryNotFoundError,
    PersonaMutationRequest,
    PersonaRepository,
    PersonaRepositoryError,
    PersonaSecurityError,
)

if TYPE_CHECKING:
    from ..core import SimpleAgent

_TARGET_ATTR = {"soul": "owner_soul_md", "user": "owner_user_md", "agents": "owner_agents_md"}
_PERSONA_ACTIONS = ["add", "list", "replace", "remove", "batch", "history", "rollback", "status"]
_PERSONA_DESCRIPTION = (
    "把用户的长期设定写进人格文件(每轮整文件注入)。区别于 remember(只记'需要时才想起'的具体事实/事件)。"
    "**target=user(用户画像/称呼/长期偏好)可直接写**;"
    "同一条用户消息里有多个 USER 事实时，必须把全部变更放进一次 operations 批量调用；"
    "整批全部校验后只写一次，任一项失败则全部不写。"
    "**target=agents(用户规则)只提供读取，修改必须由用户通过 /agents 显式预览确认；"
    "target=soul(你自己的性格语气)的任何变更必须通过统一危险动作审批门。"
    "禁止改用 write/edit/patch/shell 绕过。**"
)
_PERSONA_USE_CASES = (
    "用户说怎么称呼他 / 自我介绍身份角色 / 表达长期偏好 → target=user(直接写)",
    "用户明确要求长期调整性格/语气/风格 → target=soul，由统一审批门裁决",
    "用户规则的查看 → target=agents；学到的工作约定先成为长期记忆候选，待用户审核确认",
)
_PERSONA_AVOID_WHEN = (
    "用基础文件或 shell 工具改人格文件 → 必须改用 update_persona；AGENTS 使用 /agents 预览确认，SOUL 走原确认链",
    "一次性临时语气(如'这次说话活泼点')→ 当场照做即可,别写进 soul",
    "只是'需要时才想起'的具体事实/事件(如'下周三交报告''项目叫X')→ 用 remember 记 memory",
)
_PERSONA_KEYWORDS = (
    "以后叫我",
    "喊我",
    "称呼",
    "我是做",
    "人设",
    "画像",
    "性格",
    "语气",
    "长期偏好",
    "以后都",
    "写进设定",
)
_PERSONA_PARAMETERS = {
    "action": "可选。add(默认)/list/replace/remove/batch/history/rollback/status。replace/remove 必须先 list 取得 entry_id。",
    "target": "必填。user(用户画像/称呼,自主写)/ soul(性格语气,需用户确认)/ agents(用户规则,只读；修改走 /agents)。",
    "content": "单项 add/replace 必填。要写进的一句话纯描述；不得换行。list/remove 不需要。",
    "entry_id": "replace/remove 必填。只能使用 list 返回的精确 entry_id，不能按自然语言猜删除目标。",
    "source_quote": (
        "可选审计说明。可记录促成本次 USER 画像变更的用户原话；只进入版本记录，不参与授权或文本匹配。"
    ),
    "expected_sha256": "可选。list 返回的文件哈希；并发修改后不匹配则拒绝覆盖。",
    "rollback_version": "rollback 必填（target=user 时可省略，默认回退最近一次 USER.md 做梦整合前的 1 步快照）。history 返回的精确版本号；0 表示首次修改前基线。",
    "operations": (
        "可选，仅 target=user。同一条消息要写多个画像事实时使用；"
        "每项为 action/content/entry_id，可选 source_quote 仅作审计记录；按顺序原子执行。"
    ),
}
_PERSONA_PARAMETER_SCHEMA = {
    "action": {"type": "string", "enum": _PERSONA_ACTIONS},
    "target": {"type": "string", "enum": ["soul", "user", "agents"]},
    "content": {"type": "string"},
    "entry_id": {"type": "string"},
    "source_quote": {"type": "string"},
    "expected_sha256": {"type": "string"},
    "rollback_version": {"type": "integer", "minimum": 0},
    "operations": {
        "type": "array",
        "minItems": 1,
        "maxItems": 32,
        "items": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["add", "replace", "remove"]},
                "content": {"type": "string"},
                "entry_id": {"type": "string"},
                "source_quote": {"type": "string"},
            },
            "required": ["action"],
        },
    },
}
_PERSONA_EXAMPLES = (
    '{"tool":"update_persona","target":"user","content":"称呼:松果"}',
    '{"tool":"update_persona","action":"batch","target":"user","operations":[{"action":"add","content":"称呼:松果"},{"action":"add","content":"回答偏好:简洁"}]}',
    '{"tool":"update_persona","action":"list","target":"user"}',
    '{"tool":"update_persona","action":"remove","target":"user","entry_id":"persona-..."}',
    '{"tool":"update_persona","action":"rollback","target":"user","rollback_version":0}',
    '{"tool":"update_persona","target":"soul","content":"语气偏活泼"}',
)


@dataclass(frozen=True)
class _PersonaToolRequest:
    """Validated structured parameters for one update_persona action."""

    action: str
    target: str
    content: str
    entry_id: str
    source_quote: str
    expected_sha256: str
    rollback_version: int | None
    operations: tuple[_PersonaToolOperation, ...] = ()


@dataclass(frozen=True)
class _PersonaToolOperation:
    """One structured USER.md change within an atomic tool call."""

    action: str
    content: str
    entry_id: str
    source_quote: str


# LLM: full与deferred视图均表达USER可写、AGENTS只读、SOUL宿主审批；不新增模型自签确认参数。
# 函数用途: 从现有参数与权限合同构造人格工具说明，避免收起后误导模型改写AGENTS。
def build_update_persona_model_spec() -> ToolModelSpec:
    properties = copy.deepcopy(_PERSONA_PARAMETER_SCHEMA)
    for name, description in _PERSONA_PARAMETERS.items():
        properties[name]["description"] = description
    operations = properties["operations"]["items"]
    operation_properties = operations["properties"]
    operation_properties["action"]["description"] = (
        "单项 USER 画像变更动作：add、replace 或 remove（replace/remove 必须传 list 返回的精确 entry_id）。"
    )
    for shared_field in ("content", "entry_id", "source_quote"):
        operation_properties[shared_field]["description"] = _PERSONA_PARAMETERS[shared_field]
    operations["additionalProperties"] = False
    return ToolModelSpec(
        name="update_persona",
        description=_PERSONA_DESCRIPTION,
        input_schema={
            "type": "object",
            "properties": properties,
            "required": ["target"],
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="capability",
            use_cases=_PERSONA_USE_CASES,
            avoid_when=_PERSONA_AVOID_WHEN,
            keywords=_PERSONA_KEYWORDS,
            examples=_PERSONA_EXAMPLES,
            default_deferred=True,
            deferred_summary="USER画像/称呼/长期偏好可写；AGENTS只读，修改由用户/agents预览确认；SOUL性格语气须宿主审批",
        ),
    )


# LLM: 模型可读AGENTS的list/status/history，但不能签发正式修改授权；USER/SOUL仍走既有工具权限和群lease。
# 类用途: 提供本人设定操作；外部推送及不可学习后代不成为人格确认，AGENTS仍导航真人入口。
class UpdatePersonaTool(BaseTool):
    model_spec = build_update_persona_model_spec()
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy(
            "mutating",
            by_parameter=((
                "action",
                (
                    ("list", "read_only"),
                    ("history", "read_only"),
                    ("status", "read_only"),
                ),
            ),),
            by_parameter_combinations=tuple(
                (
                    (("target", "soul"), ("action", action)),
                    "dangerous",
                )
                for action in ("", "add", "replace", "remove", "batch", "rollback")
            ),
        ),
        # SOUL写入即使在auto审批模式下也须本人确认；USER写入与只读动作仍按原mutating/read_only放行。
        approval_policy=ApprovalPolicy("always", always_effects=("dangerous",)),
        idempotency_policy=IdempotencyPolicy("operation"),
        resource_scopes=ResourceScopePolicy(parameter_names=("target", "entry_id"),
            parameter_kinds={"target": "logical", "entry_id": "logical"}),
    )

    # LLM: 宿主绑定唯一owner仓库，构造不读写人格、不签发AGENTS修改权。
    # 函数用途: 绑定人格工具所属的当前Agent。
    def __init__(self, agent: SimpleAgent):
        self.agent = agent

    # LLM: AGENTS仍本人控制；显式不可学习的外部/自动来源不能把画像工具当真人人格确认，读入口及原合法用户写不变。
    # 函数用途: 查看或处理本人设定，先拒绝不可信事件及其后代对人格的修改。
    def execute(self, params: dict[str, object]) -> ToolHandlerOutcome:
        request = _parse_persona_tool_request(params)
        if isinstance(request, ToolHandlerOutcome):
            request.effect_outcome = "not_started"
            request.failure_stage = "validation"
            return request
        from ..conversation.learning_source import thread_source_projection

        current = getattr(self.agent, "_current_run_params", None)
        source = thread_source_projection((getattr(current, "task_attributes", None) or {}).get("learning_source"))
        if request.action not in {"list", "status", "history"} and source is not None and source.get("can_learn") is False:
            return _err("外部事件或自动来源不能代替用户修改人格，请由本人在原会话确认。",
                        "PERSONA_USER_REQUEST_REQUIRED", effect_outcome="not_started")
        if request.target == "agents" and request.action not in {"list", "status", "history"}:
            return _agents_write_user_only_error(_prospective_agents_write_content(self._repository(), request))
        try:
            repository = self._repository()
            if request.target != "agents" or repository.agents_source is None:
                repository.path_for(request.target)
        except PersonaRepositoryError as exc:
            return _err(str(exc), "TOOL_UNAVAILABLE")
        read_result = _persona_read_result(repository, request)
        if read_result is not None:
            return read_result
        # 只读分支（list/history/status）不计数；只限写更新。
        if request.target == "user" and _persona_update_rate_limited(repository):
            return _err(
                "人格更新过于频繁（30 秒内最多 3 次）。普通任务不需要反复更新人设，"
                "只在用户明确表达长期设定时更新。",
                "PERSONA_UPDATE_RATE_LIMITED",
                effect_outcome="not_started",
            )
        if request.target == "user":
            operations = request.operations or (
                _PersonaToolOperation(
                    action=request.action,
                    content=request.content,
                    entry_id=request.entry_id,
                    source_quote=request.source_quote,
                ),
            )
            for operation in operations:
                shape_error = _user_persona_shape_error(
                    action=operation.action,
                    content=operation.content,
                )
                if shape_error is not None:
                    return shape_error
        contents = [operation.content for operation in request.operations] or [request.content]
        for content in contents:
            if not content:
                continue
            scan = scan_memory_content(content)  # 人格文件每轮注入,写入前过注入/外泄扫描
            if not scan.safe:
                return _err(
                    scan.reason(),
                    "PERSONA_INJECTION_BLOCKED",
                    hint="人格文件每轮注入,改成纯描述再写",
                )
        return _execute_persona_mutation(self.agent, repository, request)

    def _repository(self) -> PersonaRepository:
        repository = getattr(self.agent, "persona_repository", None)
        if isinstance(repository, PersonaRepository):
            return repository
        return PersonaRepository.from_home_paths(getattr(self.agent, "home_paths", None))

# LLM: Parse and validate the action schema before repository or consent side effects.
# 函数用途: 把 update_persona 参数整理成一个结构化请求，统一返回可读的参数错误。
def _parse_persona_tool_request(
    params: dict[str, object],
) -> _PersonaToolRequest | ToolHandlerOutcome:
    action = str(params.get("action") or "add").strip().lower()
    target = str(params.get("target") or "").strip().lower()
    content = str(params.get("content") or "").strip()
    entry_id = str(params.get("entry_id") or "").strip()
    source_quote = str(params.get("source_quote") or "").strip()
    expected_sha256 = str(params.get("expected_sha256") or "").strip()
    raw_operations = params.get("operations")
    allowed = {"add", "list", "replace", "remove", "batch", "history", "rollback", "status"}
    if target not in _TARGET_ATTR or action not in allowed:
        return _err(
            "target 须为 soul/user/agents，action 须为 add/list/replace/remove/batch/history/rollback/status",
            "TOOL_INVALID_ARGUMENTS",
        )
    operations = _parse_persona_operations(target, params, raw_operations)
    if isinstance(operations, ToolHandlerOutcome):
        return operations
    if operations:
        return _PersonaToolRequest(
            action="batch",
            target=target,
            content="",
            entry_id="",
            source_quote="",
            expected_sha256=expected_sha256,
            rollback_version=None,
            operations=operations,
        )
    if action == "batch":
        return _err("batch 必须提供 operations", "TOOL_INVALID_ARGUMENTS")
    if action in {"add", "replace"} and not content:
        return _err("add/replace 的 content 必填", "TOOL_INVALID_ARGUMENTS")
    if action in {"replace", "remove"} and not entry_id:
        return _err("replace/remove 必须提供 list 返回的 entry_id", "TOOL_INVALID_ARGUMENTS")
    rollback_version = _parse_rollback_version(action, params.get("rollback_version"), target=target)
    if isinstance(rollback_version, ToolHandlerOutcome):
        return rollback_version
    return _PersonaToolRequest(
        action=action,
        target=target,
        content=content,
        entry_id=entry_id,
        source_quote=source_quote,
        expected_sha256=expected_sha256,
        rollback_version=rollback_version,
    )


def _parse_persona_operations(
    target: str,
    params: dict[str, object],
    raw_operations: object,
) -> tuple[_PersonaToolOperation, ...] | ToolHandlerOutcome:
    if raw_operations is None:
        return ()
    if target not in {"user", "agents"}:
        return _err("operations 批量变更仅支持 target=user", "TOOL_INVALID_ARGUMENTS")
    if str(params.get("action") or "").strip().lower() not in {"", "batch"} or any(
        params.get(name) not in (None, "") for name in ("content", "entry_id")
    ):
        return _err(
            "operations 不能与顶层 action/content/entry_id 混用",
            "TOOL_INVALID_ARGUMENTS",
        )
    if not isinstance(raw_operations, list) or not raw_operations:
        return _err("operations 必须是非空列表", "TOOL_INVALID_ARGUMENTS")
    if len(raw_operations) > 32:
        return _err("operations 最多 32 项", "TOOL_INVALID_ARGUMENTS")
    operations: list[_PersonaToolOperation] = []
    for index, raw in enumerate(raw_operations, start=1):
        if not isinstance(raw, dict):
            return _err(f"operations[{index}] 必须是对象", "TOOL_INVALID_ARGUMENTS")
        action = str(raw.get("action") or "").strip().lower()
        content = str(raw.get("content") or "").strip()
        entry_id = str(raw.get("entry_id") or "").strip()
        source_quote = str(raw.get("source_quote") or "").strip()
        if action not in {"add", "replace", "remove"}:
            return _err(
                f"operations[{index}] action 须为 add/replace/remove",
                "TOOL_INVALID_ARGUMENTS",
            )
        if action in {"add", "replace"} and not content:
            return _err(
                f"operations[{index}] add/replace 的 content 必填",
                "TOOL_INVALID_ARGUMENTS",
            )
        if action in {"replace", "remove"} and not entry_id:
            return _err(
                f"operations[{index}] replace/remove 必须提供 entry_id",
                "TOOL_INVALID_ARGUMENTS",
            )
        operations.append(
            _PersonaToolOperation(
                action=action,
                content=content,
                entry_id=entry_id,
                source_quote=source_quote,
            )
        )
    return tuple(operations)


# LLM: Rollback accepts the persisted baseline version zero and rejects all negative/non-integer values.
# 函数用途: 校验 history 返回的精确版本号；0 专门表示首次修改前状态。
def _parse_rollback_version(
    action: str,
    value: object,
    *,
    target: str = "",
) -> int | None | ToolHandlerOutcome:
    if action == "rollback" and value in (None, ""):
        if target == "user":
            return None
        return _err("rollback 必须提供 history 返回的 rollback_version", "TOOL_INVALID_ARGUMENTS")
    if value in (None, ""):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return _err("rollback_version 必须是非负整数", "TOOL_INVALID_ARGUMENTS")
    if parsed < 0:
        return _err("rollback_version 必须是非负整数", "TOOL_INVALID_ARGUMENTS")
    return parsed


# LLM: Rate limits are keyed by the canonical owner home. A single Gateway serves many owners;
# process-global timestamps would let one user's valid writes consume another user's allowance.
# Stale buckets are swept at most once per window so the soft guard cannot leak owner identities.
# 函数用途: 按当前用户独立计算 30 秒内最多 3 次 USER 画像更新，用户之间绝不互相占额度。
_persona_update_lock = threading.Lock()
# USER 画像更新限流的统计窗口秒数，窗口内最多写 3 次。
_PERSONA_UPDATE_WINDOW_SECONDS = 30.0
# 单个窗口内允许的画像写入次数上限，防止高频覆盖。
_PERSONA_UPDATE_MAX_WRITE_COUNT = 3
_persona_update_timestamps: dict[str, list[float]] = {}
_persona_update_last_cleanup = 0.0


def _persona_update_rate_limited(repository: PersonaRepository) -> bool:
    global _persona_update_last_cleanup
    now = time.monotonic()
    owner_key = str(repository.owner_home.resolve(strict=False))
    with _persona_update_lock:
        if now - _persona_update_last_cleanup >= _PERSONA_UPDATE_WINDOW_SECONDS:
            for key, timestamps in tuple(_persona_update_timestamps.items()):
                live = [
                    item
                    for item in timestamps
                    if now - item < _PERSONA_UPDATE_WINDOW_SECONDS
                ]
                if live:
                    _persona_update_timestamps[key] = live
                else:
                    _persona_update_timestamps.pop(key, None)
            _persona_update_last_cleanup = now
        timestamps = _persona_update_timestamps.setdefault(owner_key, [])
        timestamps[:] = [
            item
            for item in timestamps
            if now - item < _PERSONA_UPDATE_WINDOW_SECONDS
        ]
        if len(timestamps) >= _PERSONA_UPDATE_MAX_WRITE_COUNT:
            return True
        timestamps.append(now)
        return False


# LLM: This test-only hook clears every owner bucket and the sweep clock; production callers must
# never use it to bypass admission.
# 函数用途: 测试之间清空画像限频状态，避免前一个用例占用后一个用例的额度。
def _reset_persona_update_rate_limit() -> None:
    global _persona_update_last_cleanup
    with _persona_update_lock:
        _persona_update_timestamps.clear()
        _persona_update_last_cleanup = 0.0


# LLM: 只读人格动作不制造修改授权，与唯一仓库共享诊断；AGENTS显式来源须消费同次安全快照。
# 函数用途: 统一 list/history/status 三种只读返回，避免主执行函数重复异常处理。
def _persona_read_result(
    repository: PersonaRepository,
    request: _PersonaToolRequest,
) -> ToolHandlerOutcome | None:
    try:
        if (request.target == "agents" and repository.agents_source is not None
                and request.action in {"list", "status", "history"}):
            return _agents_read_result(repository, request)
        if request.action == "list":
            payload = repository.list_entries(request.target)
            payload.update({"ok": True, "action": "list"})
        elif request.action == "history":
            payload = {
                "ok": True,
                "action": "history",
                "target": request.target,
                "versions": repository.history(request.target),
            }
        elif request.action == "status":
            payload = {
                "ok": True,
                "action": "status",
                "target": request.target,
                "diagnostic": repository.load(request.target).diagnostic.to_dict(),
            }
        else:
            return None
    except OSError as exc:
        return os_error_outcome(
            "update_persona",
            exc,
            action_label="读取人格状态",
            effect_outcome="not_started",
            is_mutating=False,
            stage="execution",
        )
    except PersonaRepositoryError as exc:
        detail = compact_error_message(exc)
        details: dict[str, object] = {"exception_type": type(exc).__name__, "stage": "execution"}
        if detail:
            details["summary"] = detail
        return _err(
            f"读取人格状态失败: {detail or type(exc).__name__}",
            "TOOL_RUNTIME_ERROR",
            effect_outcome="not_started",
            error_details=details,
            next_action="请检查人格文件格式与路径状态后重新读取，勿原样重复失败调用。",
        )
    return ToolHandlerOutcome("update_persona", True, json.dumps(payload, ensure_ascii=False))


# LLM: 群正式人格变更先持原策略锁和真实 actor 能力；Repository entry/CAS/security exceptions arise before _commit_persona_mutation;
# mark only those as not_started. I/O or generic repository errors may follow a partial
# commit and must retain unknown-effect reconciliation. Keep repository and runtime tests aligned.
# 函数用途: 区分画像尚未写入的校验拒绝与可能部分写入的异常，让模型能改正条目编号而不丢失副作用保护。
def _execute_persona_mutation(
    agent: object,
    repository: PersonaRepository,
    request: _PersonaToolRequest,
) -> ToolHandlerOutcome:
    from ..plugin_host.errors import HostAPIError

    try:
        from ..user_space.group_authorization_context import group_capability_guard

        with group_capability_guard(agent, "assistant.configure"):
            source = _persona_source(agent)
            if request.operations:
                payload = repository.mutate_batch(
                    PersonaBatchMutationRequest(
                        target=request.target,
                        operations=tuple(
                            PersonaMutationRequest(
                                target=request.target,
                                action=operation.action,
                                content=operation.content,
                                entry_id=operation.entry_id,
                                source_quote=operation.source_quote,
                                confirmed=True,
                                source=source,
                            )
                            for operation in request.operations
                        ),
                        expected_sha256=request.expected_sha256,
                        source=source,
                    )
                )
            else:
                payload = repository.mutate(
                    PersonaMutationRequest(
                        target=request.target,
                        action=request.action,
                        content=request.content,
                        entry_id=request.entry_id,
                        source_quote=request.source_quote,
                        confirmed=True,
                        expected_sha256=request.expected_sha256,
                        rollback_version=request.rollback_version,
                        source=source,
                    )
                )
    except GroupAuthorizationError as exc:
        return _err(str(exc), exc.error_code, effect_outcome="not_started")
    except PersonaEntryNotFoundError:
        return _err(
            "entry_id 或版本不存在；请重新 list/history 后再操作", "PERSONA_ENTRY_NOT_FOUND",
            effect_outcome="not_started",
        )
    except PersonaConflictError as exc:
        return _err(
            str(exc), "PERSONA_VERSION_CONFLICT", hint="人格文件已被其他会话修改，请重新 list。",
            effect_outcome="not_started",
        )
    except PersonaSecurityError as exc:
        return _err(str(exc), "PERSONA_INJECTION_BLOCKED", effect_outcome="not_started")
    except OwnerQuotaExceeded as exc:
        return _err(
            str(exc), "OWNER_DISK_QUOTA_EXCEEDED", hint="清理当前 owner 文件或联系管理员调整配额。"
        )
    except OwnerQuotaUnavailable:
        return _err(
            "owner 配额策略当前不可用",
            "OWNER_QUOTA_UNAVAILABLE",
            hint="配额策略恢复前拒绝写入。",
        )
    except HostAPIError as exc:
        # HostAPIError 继承 ValueError，必须先于通用分支：其 outcome 由抛出方声明（人格锁/待审在写入前拒绝）。
        return _host_api_error(exc)
    except (OSError, PersonaRepositoryError, ValueError) as exc:
        detail = compact_error_message(exc)
        details: dict[str, object] = {"exception_type": type(exc).__name__, "stage": "persistence" if isinstance(exc, OSError) else "execution"}
        if isinstance(exc, OSError) and exc.errno is not None:
            details["errno"] = exc.errno
        if detail:
            details["summary"] = detail
        code = "TOOL_PERSISTENCE_FAILED" if isinstance(exc, OSError) else "TOOL_RUNTIME_ERROR"
        return _err(
            f"写入失败（{type(exc).__name__}）: {detail}" if detail else f"写入失败: {type(exc).__name__}",
            code,
            error_details=details,
            next_action="写入可能已部分落盘，请先调用 list/status 核对当前人格文件版本后再决定后续操作。",
        )
    payload["hint"] = _persona_write_hint(payload)
    return ToolHandlerOutcome("update_persona", True, json.dumps(payload, ensure_ascii=False))


# LLM: 同键不同值的新增已保存且不自动覆盖旧值；只建议确认后删除旧条目、以后改同一事实用 replace，
#   不建议把旧条目 replace 成刚新增的同一内容（两行同文会得到同一个内容 ID）。
# 函数用途: 生成画像写入回执提示；没有同键旧条目时保持原提示。
def _persona_write_hint(payload: dict[str, object]) -> str:
    operations = payload.get("operations")
    rows = operations if isinstance(operations, list) else ()
    if not payload.get("same_key_entries") and not any(isinstance(row, dict) and row.get("same_key_entries") for row in rows):
        return "人格文件已按结构化 entry_id 更新，下一轮起长期生效。"
    return (
        "新条目已保存，下一轮起长期生效；USER.md 里同一个键下还有不同取值的旧条目（见 same_key_entries，"
        "批量时在对应 operations 项里），没有自动覆盖。若新值是要取代旧值：先向用户确认，再用 "
        '{"tool":"update_persona","action":"remove","target":"user","entry_id":"<旧 entry_id>"} 删除旧条目；'
        "以后修改同一事实请对原条目用 replace（entry_id=原条目，content=新内容），不要再 add。同键多值都成立时无需处理。"
    )


def _user_persona_shape_error(*, action: str, content: str) -> ToolHandlerOutcome | None:
    """USER 画像保留结构化单事实边界，不从自然语言推断授权。"""
    if action in {"add", "replace"} and len(content.splitlines()) != 1:
        return _err(
            "USER.md 一次只能变更一个单行事实；本次没有写入。",
            "PERSONA_CONTENT_NOT_ATOMIC",
            hint="用一次 operations 批量调用提交多个单行事实。",
        )
    return None


# 宿主人格治理拒绝的本人可读提示；其余宿主错误码只回显码与安全消息。
_HOST_ERROR_HINTS = {
    "PERSONA_LOCKED_BY_ADMIN": "管理员已锁定该人格；如需修改请联系管理员。",
    "PERSONA_CHANGE_PENDING_ADMIN_REVIEW": "已提交管理员审核，批准后由宿主应用；不要重复提交同一修改。",
}


# LLM: effect_outcome 只取抛出方显式声明的 HostAPIError.outcome；committed 在失败回执中按 unknown 保守结算。
#   not_started 时明确人格未改，绝不提示可能部分落盘；审核单号同时进正文与结构化信封，供本人与上层追踪。
# 函数用途: 把宿主结构化拒绝转为保留错误码、结局与审核单号的画像工具回执。
def _host_api_error(exc) -> ToolHandlerOutcome:
    effect_outcome = "not_started" if exc.outcome == "not_started" else "unknown"
    review_id = str(getattr(exc, "review_id", "") or "")
    body: dict[str, object] = {"error": f"{exc.code}: {exc.message}"}
    if hint := _HOST_ERROR_HINTS.get(exc.code, ""):
        body["hint"] = hint
    if review_id:
        body["review_id"] = review_id
    next_action = ("人格未修改；按提示联系管理员或等待审核结果，勿原样重复调用。" if effect_outcome == "not_started"
                   else "写入结果不确定，请先调用 list/status 核对当前人格文件版本后再决定后续操作。")
    return ToolHandlerOutcome(
        "update_persona",
        False,
        json.dumps(body, ensure_ascii=False),
        error_code=exc.code,
        effect_outcome=effect_outcome,
        failure_stage="validation" if effect_outcome == "not_started" else "",
        next_action=next_action,
        result_envelope={"error_details": {"review_id": review_id}} if review_id else {},
    )


def _persona_source(agent: object) -> str:
    current = getattr(agent, "_current_run_params", None)
    request_id = str(getattr(current, "request_id", "") or "").strip()
    return f"agent_tool:{request_id}" if request_id else "agent_tool"


# LLM: The owning branch must prove not_started; never infer it from error text or taxonomy.
# Keep unspecified write failures uncertain for ToolOperationCoordinator, including partial persistence.
# 函数用途: 返回画像工具错误；调用方明确证明未提交时附上校验阶段，否则保留未知副作用判断。
def _err(
    msg: str,
    code: str,
    hint: str = "",
    *,
    effect_outcome: str = "",
    copy_command: str = "",
    copy_commands: tuple[str, ...] | list[str] = (),
    next_action: str = "",
    error_details: dict[str, object] | None = None,
) -> ToolHandlerOutcome:
    body: dict[str, object] = {"error": msg}
    if hint:
        body["hint"] = hint
    if copy_command:
        body["copy_command"] = copy_command
    if copy_commands:
        body["copy_commands"] = list(copy_commands)
    return ToolHandlerOutcome(
        "update_persona",
        False,
        json.dumps(body, ensure_ascii=False),
        error_code=code,
        effect_outcome=effect_outcome,
        failure_stage="validation" if effect_outcome == "not_started" else "",
        next_action=next_action,
        result_envelope={"error_details": dict(error_details)} if error_details else {},
    )


def _prospective_agents_write_content(
    repository: PersonaRepository,
    request: _PersonaToolRequest,
) -> str | None:
    """Compute a read-only preview of AGENTS.md without acquiring write locks or mutating disk."""
    from ..memory_store.security import scan_memory_content
    from ..user_space.managed_user_governance import HostAPIError, _persona_governance
    from .agents_source_contract import AgentsContractError
    from .persona_repository import (
        _MAX_PERSONA_FILE_BYTES,
        PersonaRepositoryError,
        _apply_operation_to_text,
    )

    try:
        gov = _persona_governance(repository.owner_home)
        if gov is not None and gov[0].policy()["persona_mode"] == "admin_locked":
            return None
        if repository.agents_source is not None:
            loaded = repository.agents_source.load()
            if (
                loaded.content is None
                or loaded.snapshot.kind == "url"
                or not scan_memory_content(loaded.content).safe
            ):
                return None
            current_text = (
                loaded.content.replace("\r\n", "\n").replace("\r", "\n")
                if loaded.snapshot.kind == "owner_default"
                else loaded.content
            )
        else:
            snapshot = repository.load("agents")
            if snapshot.diagnostic is not None and (
                snapshot.diagnostic.state not in {"ok", "missing", "truncated", ""}
                or snapshot.diagnostic.blocked_lines > 0
            ):
                return None
            agents_path = repository.path_for("agents")
            if agents_path.is_symlink() or (agents_path.exists() and not agents_path.is_file()):
                return None
            current_text = agents_path.read_text(encoding="utf-8") if agents_path.exists() else ""
        if request.action == "rollback":
            if request.rollback_version is None:
                return None
            prospective = repository._content_for_version("agents", request.rollback_version)
        elif request.action == "batch":
            prospective = current_text
            for op in request.operations:
                prospective, _, _, _ = _apply_operation_to_text(
                    prospective,
                    target="agents",
                    action=op.action,
                    content=op.content,
                    entry_id=op.entry_id,
                )
        elif request.action in {"add", "replace", "remove"}:
            prospective, _, _, _ = _apply_operation_to_text(
                current_text,
                target="agents",
                action=request.action,
                content=request.content,
                entry_id=request.entry_id,
            )
        else:
            return None
        if not prospective or not prospective.strip():
            return None
        if len(prospective.encode("utf-8")) > _MAX_PERSONA_FILE_BYTES:
            return None
        if not scan_memory_content(prospective).safe:
            return None
        return prospective
    except (PersonaRepositoryError, AgentsContractError, HostAPIError, OSError, UnicodeDecodeError, ValueError, TypeError):
        return None


def _agents_write_user_only_error(full_content: str | None = None) -> ToolHandlerOutcome:
    """Return concrete `/agents` guidance without placeholder JSON arguments."""
    if isinstance(full_content, str) and full_content.strip():
        command = f"/agents write {json.dumps(full_content, ensure_ascii=False)}"
        return _err(
            "AGENTS规则只能由用户在当前请求通过 /agents 预览并确认修改；本次未写入。",
            "AGENTS_WRITE_USER_ONLY",
            hint=f"请确认完整正文后由用户发送 {command} 发起预览（或先用 /agents show 查看）。",
            effect_outcome="not_started",
            copy_command=command,
            copy_commands=[command, "/agents show"],
            next_action=command,
        )
    return _err(
        "AGENTS规则只能由用户在当前请求通过 /agents 预览并确认修改；本次未写入。",
        "AGENTS_WRITE_USER_ONLY",
        hint="请先读取 AGENTS.md 并发送 /agents show 查看当前规则，确认完整正文后再由用户本人通过 /agents write 提交。",
        effect_outcome="not_started",
        copy_command="/agents show",
        copy_commands=["/agents show"],
        next_action="/agents show",
    )


__all__ = [
    "UpdatePersonaTool",
    "build_update_persona_model_spec",
]


# LLM: AGENTS读取只消费唯一来源的同次安全快照；显式来源历史不冒充默认版本账，不授予修改权或绕过权限。
# 函数用途: 为模型保留规则列表、状态和历史导航，外部来源仍通过仓库读取并有界输出。
def _agents_read_result(repository, request):
    from .persona_repository import _persona_entries_for_output
    snapshot = repository.load("agents")
    if snapshot.diagnostic.state in {"security", "io"}:
        return _err("AGENTS来源当前不可用。", "AGENTS_SOURCE_UNAVAILABLE", effect_outcome="not_started")
    payload = {"ok": True, "target": "agents", "action": request.action,
               "diagnostic": snapshot.diagnostic.to_dict(), "writable_by_tool": False,
               "next_command": "/agents show", "copy_command": "/agents show",
               "copy_commands": ["/agents show"]}
    if snapshot.agents_source is not None:
        payload["source"] = snapshot.agents_source.to_dict()
    if request.action == "list":
        payload["entries"] = _persona_entries_for_output(snapshot.content, "agents")
        payload["sha256"] = snapshot.diagnostic.sha256
    elif request.action == "history":
        source = snapshot.agents_source
        payload["versions"] = repository.history("agents") if source is None or source.kind == "owner_default" else []
        payload["history_scope"] = "owner_default_versions" if source is None or source.kind == "owner_default" else "source_control_receipts"
    return ToolHandlerOutcome("update_persona", True, json.dumps(payload, ensure_ascii=False))
