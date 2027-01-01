# LLM: 持久计划经原owner/typed actor提交；成功回执的姓名沿原展示投影且在policy锁外补充，名字/回复不授权。
# 模块用途: 统一登记管理计划及多通道通知；投递引用只认当前owner认证目录，展示资料不改变权限。
from __future__ import annotations

import json
import time
from contextlib import nullcontext
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import replace
from itertools import zip_longest
from typing import TYPE_CHECKING

from ..assets.asset_description import AssetDescriptionError, apply_description, description_view
from ..assets.lookup import asset_page, asset_page_info
from ..contracts.tool_input_schema import MISPLACED_FIELD_HINTS_KEY
from ..conversation.host_actor import HostActorError, resolve_host_actor
from ..tooling.models import (
    BaseTool,
    EffectResolverPolicy,
    IdempotencyPolicy,
    ResourceScopePolicy,
    ToolHandlerOutcome,
    ToolInputPolicy,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
)
from ..user_space.group_authorization import GroupAuthorizationError
from ..user_space.group_authorization_context import group_capability_guard
from ..user_space.owner_quota import OwnerQuotaExceeded, OwnerQuotaUnavailable
from .control import SETTLE_WORDS, settle_monitor_occurrence
from .delivery_extras import (
    extras_from_params,
    extras_text,
    merged_extras,
    require_ringable,
    visible_delivery,
)
from .delivery_policy import (
    ScheduleDeliveryTargetUnauthorized,
    available_delivery_targets,
    creation_delivery,
    delivery_from_params,
    normalize_delivery,
    validate_delivery_targets,
    verified_target_row,
)
from .event_source_tool import (
    EventSourceInputError,
    prepare_event_sources,
    schedule_from_event_input,
)
from .execution_policy import (
    capture_business_context,
    normalize_execution,
    validate_execution_for_agent,
)
from .monitor_attention import (
    NoticePolicyError,
    notice_switch_patch,
    notice_switch_settings,
    origin_problem,
)
from .monitor_state import (
    MonitorAssetChange,
    MonitorAssetInputError,
    monitor_create_precheck,
    monitor_description_from_definition,
    monitor_detail_fields,
    monitor_list_fields,
    monitor_logic_version,
    monitor_reference_warnings,
    prior_monitor_snapshots,
    read_description_block,
    read_description_blocks,
    same_definition_value,
    set_monitor_description,
)
from .notice_reach import outcome_text
from .policy import normalize_policy
from .repository import (
    SchedulerConflictError,
    SchedulerJobCreateRequest,
    SchedulerNotFoundError,
    SchedulerRepositoryError,
    SchedulerStateError,
    normalize_credential_targets,
)
from .rules import RULES_DEPRECATED_MESSAGE
from .schedule import ScheduleValidationError, build_schedule, iso_from_timestamp, parse_instant

if TYPE_CHECKING:
    from ..core import SimpleAgent

_ACTIONS = {
    "create": "登记，不立即跑",
    "list": "分页列表",
    "search": "查ID",
    "get": "查详情",
    "update": "改定义",
    "revert": "撤销修改",
    "update_delivery": "只改通知",
    "delivery_targets": "查通知目标",
    "pause": "暂停",
    "resume": "恢复",
    "settle": "结清",
    "delete": "删除并停跑",
    "takeover": "接管通知",
    "execution": "查执行、等待原因、预约时长",
    "cancel": "只停当轮",
    "recover": "核对中断卡顿",
    "run_now": "预约一轮",
    "history": "查历史(上次limit=1)和等待轮次",
    "status": "调度状态",
}
_REMOVED_PARAMS = frozenset({
    "precheck", "postcheck", "execution_target", "use_llm", "uses", "new_monitor_basis",
    "candidate", "description_after_switch", "parity", "step_policies", "switch_policy",
})


def _build_compact_subschemas() -> dict[str, dict[str, object]]:
    event_source = {
        "type": "object",
        "additionalProperties": False,
        "description": "订阅群消息",
        "properties": {
            "source_message_refs": {"type": "array", "items": {"type": "string"}, "description": "消息引用"},
            "source_message_ids": {"type": "array", "items": {"type": "string"}, "description": "om_消息ID"},
            "min_interval_seconds": {"type": "integer", "description": "最小间隔秒"},
            "max_batch_events": {"type": "integer", "description": "单批条数"},
        },
    }
    delivery = {
        "type": "object",
        "additionalProperties": False,
        "description": "通知策略",
        "properties": {
            "mode": {"type": "string", "description": "origin/local/none/bound/multi等"},
            "reply_policy": {"type": "string", "enum": ["always", "explicit"], "description": "explicit仅对外事项发"},
            "include_origin": {"type": "boolean", "description": "兼发原会话"},
            "follow_latest_channel_session": {"type": "boolean", "description": "跟随新会话"},
            "targets": {
                "type": "array",
                "description": "已认证目标",
                "items": {"type": "object", "description": "target_kind/binding_id"},
            },
            "urgent": {"type": "array", "items": {"type": "string"}, "description": "加急：app/sms/phone"},
            "urgent_on_failure": {"type": "boolean", "description": "失败加急"},
            "notify": {"type": "object", "description": "通知机器人另发people(姓名/手机号/邮箱/@成员)，可加urgent"},
        },
    }
    return {"event_source": event_source, "delivery": delivery}


def build_schedule_tool_model_spec() -> ToolModelSpec:
    subschemas = _build_compact_subschemas()
    file_event_limit = "没有本地文件变化事件源"
    return ToolModelSpec(
        name="schedule",
        description=(
            "定时监控=触发+prompt+可选pre_script（exit 0且stdout为空则跳过模型，否则连输出交模型）。"
            "多步用scripts。"
            f"{file_event_limit}，先说明，同意定时轮询后再创建；event_source限已授权飞书群成员或机器人消息。"
            "最快60秒，群建改需/group授权。create必填name/description/prompt/schedule_kind及时间或事件；改逻辑须同步改description。"
            "提醒delivery.mode=origin，纯巡检local，指定渠道先查delivery_targets。"
            "加急urgent、通知他人notify仅用户明说才填；短信电话花钱吵人。点名或查上次先get(name)，没有就停止并告知。"
            "结果未确认只按本人决定用action=settle（job_id、decision）：已发生done，未发生或不用not_done，重做redo。"
            "优先带提醒的run_id，多轮不明先问本人。停掉重跑先cancel再run_now，调长间隔用update。"
        ),
        input_schema={
            "type": "object",
            MISPLACED_FIELD_HINTS_KEY: {
                "rules": RULES_DEPRECATED_MESSAGE,
            },
            "properties": {
                "action": {"type": "string", "enum": list(_ACTIONS),
                           "description": "；".join(f"{key} {usage}" for key, usage in _ACTIONS.items())},
                "job_id": {"type": "string", "description": "监控ID"},
                "decision": {"type": "string", "enum": list(SETTLE_WORDS), "description": "settle必填"},
                "run_id": {"type": "string", "description": "settle原轮编号"},
                "occurrence_number": {"type": "integer", "minimum": 1, "description": "无run_id时的序号"},
                "query": {"type": "string", "description": "search关键词"},
                "name": {"type": "string", "description": "get/search查全名、别名或ID"},
                "description": {"type": "string", "description": "简明说明"},
                "prompt": {"type": "string", "description": "执行指令"},
                "pre_script": {"type": ["string", "null"], "description": "固定脚本ID，空清除"},
                "pre_script_inputs": {"type": ["object", "null"], "description": "脚本输入"},
                "credential_targets": {"type": "array", "items": {"type": "string"}, "description": "凭据目标"},
                "schedule_kind": {"type": "string", "enum": ["at", "every", "cron", "event_source"], "description": "触发类型"},
                "event_source": subschemas["event_source"],
                "at": {"type": "string", "description": "带时区ISO-8601"},
                "after_seconds": {"type": "integer", "description": "at相对秒数"},
                "every_seconds": {"type": "integer", "description": "间隔秒"},
                "anchor_at": {"description": "every锚点"},
                "cron": {"type": "string", "description": "五段cron"},
                "timezone": {"type": "string", "description": "IANA时区"},
                "misfire_grace_seconds": {"type": "integer", "description": "过点别补才填，最多晚几秒"},
                "notice_policy": {"type": "object", "description": "notify_on_failure/notify_on_recovery开关"},
                "policy": {
                    "type": "object",
                    "additionalProperties": False,
                    "description": "用户明说才填",
                    "properties": {
                        "misfire": {"type": "string", "enum": ["skip", "coalesce"], "description": "逾期策略"},
                        "queue_timeout_seconds": {"type": "integer", "description": "排队超时秒"},
                        "run_timeout_seconds": {"type": "integer", "description": "每轮总秒数含子代理，0不限"},
                        "failure_pause_after": {"type": "integer", "description": "连败N次暂停"},
                        "failure_backoff_seconds": {"type": "integer", "description": "失败退避秒"},
                        "on_failure": {"type": ["object", "null"], "description": "retry_once/investigate/after_failures/prompt"},
                    },
                },
                "skill_ids": {"type": "array", "items": {"type": "string"}, "description": "技能名"},
                "rule_id": {"type": "string", "description": "旧规则run_now用"},
                "execution": {"type": "object", "description": "mode(followup|isolated)/model_policy(inherit|fixed)/profile_id"},
                "delivery": subschemas["delivery"],
                "allow_self_repair": {"type": "boolean", "description": "自修仅用户决定"},
                "limit": {"type": "integer", "description": "list默认8最多50，search最多8"},
                "offset": {"type": "integer", "minimum": 0, "description": "续页next_offset"},
                "status": {"type": ["string", "array"], "items": {"type": "string"}, "description": "list筛active/paused，history筛状态"},
                "since": {"type": "string", "description": "起始"},
                "until": {"type": "string", "description": "截止"},
                "trigger": {"type": "string", "description": "触发类型"},
                "metadata_only": {"type": "boolean", "description": "仅元数据"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="orchestration",
            use_cases=(
                "创建、查询、修改、暂停或删除定时监控与提醒",
                "配置带固定前置脚本（pre_script）的周期检查监控",
                "手动试跑（run_now）或查看监控执行历史",
            ),
            avoid_when=(
                "当前回合等后台命令结束用 process_session，不要建监控",
                "仅维护或直接运行固定脚本用 scripts",
                "仅在当前回合编排一次性多工具调用用 tool_program",
            ),
            keywords=("提醒", "定时", "schedule", "cron", "监控", "pre_script", "消息订阅"),
            examples=(
                '{"action":"create","name":"稍后提醒","prompt":"提醒用户检查备份","description":"90 秒后提醒检查备份，仅提醒一次。","schedule_kind":"at","after_seconds":90,"delivery":{"mode":"origin"}}',
                '{"action":"create","name":"收件箱巡检","prompt":"根据前置脚本输出整理重要新邮件并提醒我。","description":"每 5 分钟先跑 check_inbox，有输出才让模型整理提醒。","schedule_kind":"every","every_seconds":300,"pre_script":"check_inbox","pre_script_inputs":{"folder":"inbox"},"delivery":{"mode":"origin"}}',
                '{"action":"list"}',
                '{"action":"get","name":"收件箱巡检"}',
                '{"action":"pause","job_id":"job_..."}',
            ),
            default_deferred=True,
            deferred_summary=f"定时监控+pre_script；飞书群成员/机器人event_source；{file_event_limit}，同意定时轮询后再创建",
        ),
    )


# LLM: 调度读写都经原 repository；元数据查询不得改变鉴权、生命周期或持久字段。
# 类用途: 管理当前 owner 的计划并查询运行和交付状态。
_FOREGROUND_SCOPE_ALLOWED = ContextVar('schedule_foreground_scope_allowed', default=True)


class ScheduleTool(BaseTool):
    # LLM: 新控制动作沿同一工具副作用和幂等策略；显式 ask 保持原权限裁决，不通过 slash 入口改变模型调用策略。
    # host_authorizer只由认证宿主适配器注入，不进入模型参数或修改Agent共享run上下文。
    # 函数用途: 装配计划工具与投递控制副作用；认证目录查询只读，更新通知仍需原CAS/creator授权。
    def __init__(self, agent: SimpleAgent, *, host_authorizer=None):
        self.agent = agent
        self._host_authorizer = host_authorizer
        self.model_spec = build_schedule_tool_model_spec()
        self.runtime_policy = ToolRuntimePolicy(
            effect_resolver=EffectResolverPolicy(
                "mutating",
                by_parameter=((
                    "action",
                    (
                        ("list", "read_only"),
                        ("search", "read_only"),
                        ("get", "read_only"),
                        ("history", "read_only"),
                        ("status", "read_only"),
                        ("delivery_targets", "read_only"),
                        ("create", "mutating"),
                        ("update", "mutating"),
                        ("revert", "mutating"),
                        ("update_delivery", "mutating"),
                        ("pause", "mutating"),
                        ("resume", "mutating"),
                        ("settle", "mutating"),
                        ("delete", "dangerous"),
                        ("takeover", "mutating"),
                        ("execution", "read_only"),
                        ("cancel", "dangerous"),
                        ("recover", "mutating"),
                        ("run_now", "dangerous"),
                    ),
                ),),
                by_parameter_combinations=(((("action", "settle"), ("decision", "redo")), "dangerous"),),
            ),
            idempotency_policy=IdempotencyPolicy("operation"),
            resource_scopes=ResourceScopePolicy(parameter_names=("job_id",),
            parameter_kinds={"job_id": "logical"}),
            input_policy=ToolInputPolicy(internal_parameters=("__tool_call_id", "__run_scope")),
        )

    def _foreground_admin(self):
        from ..user_space.owner_access import is_foreground_admin_interactive
        # 外部插件宿主保持原独立 authorizer，不继承普通前台证明。
        return (_FOREGROUND_SCOPE_ALLOWED.get() and self._host_authorizer is None
                and is_foreground_admin_interactive(self.agent))

    def execute_scoped(self, params, context):
        role = getattr(getattr(context, 'runtime_snapshot', None), 'owner_type', '')
        token = _FOREGROUND_SCOPE_ALLOWED.set(_FOREGROUND_SCOPE_ALLOWED.get() and role in {'main_agent', 'user'})
        try:
            return self.execute(params)
        finally:
            _FOREGROUND_SCOPE_ALLOWED.reset(token)

    # LLM: 群新工作在真实 actor 与原策略锁内写入；只读/停止不受新建授权门限制，失败不泄露正文。
    # 函数用途: 校验动作后调用调度账本，未认证目标保持专用错误码和not_started，不降级为其它路由。
    def execute(self, params: dict[str, object]) -> ToolHandlerOutcome:
        action = str(params.get("action") or "").strip().lower()
        metadata_only = params.get("metadata_only", False)
        if not isinstance(metadata_only, bool):
            return _error("metadata_only 必须是布尔值", "TOOL_INVALID_ARGUMENTS")
        if metadata_only and action not in {"list", "get", "history", "status"}:
            return _error("纯元数据模式仅支持查询动作", "TOOL_INVALID_ARGUMENTS", metadata_only=True)
        if action not in _ACTIONS:
            return _error("action 不受支持", "TOOL_INVALID_ARGUMENTS")
        if action in {"create", "update"}:
            if "rules" in params:
                return _error(RULES_DEPRECATED_MESSAGE, "SCHEDULER_RULES_DEPRECATED")
            removed = sorted(_REMOVED_PARAMS.intersection(params))
            if removed:
                return _error(
                    f"参数已停用：{', '.join(removed)}；请改用 pre_script + 一段话。",
                    "TOOL_INVALID_ARGUMENTS",
                )
        if action == "update_delivery" and set(params) - {"action", "job_id", "expected_version", "delivery", "delivery_policy",
                "notify_mode", "metadata_only", "__tool_call_id", "__run_scope"}:
            return _error("update_delivery 只能修改通知策略", "SCHEDULE_DELIVERY_UPDATE_FIELDS_INVALID")
        repository = getattr(self.agent, "scheduler_repository", None)
        if repository is None:
            return _error("当前 owner 的 scheduler 未装配", "TOOL_UNAVAILABLE", metadata_only=metadata_only)
        try:
            return self._execute(repository, action, params)
        except AssetDescriptionError as exc:
            return _error(str(exc), exc.code, metadata_only=metadata_only, exception_type=type(exc).__name__,
                          next_action=_description_next_action())
        except MonitorAssetInputError as exc:
            return _error(str(exc), exc.code, metadata_only=metadata_only, exception_type=type(exc).__name__)
        except EventSourceInputError as exc:
            outcome = _error(str(exc), exc.error_code, metadata_only=metadata_only, exception_type=type(exc).__name__)
            if exc.error_code.startswith('FEISHU_'):
                from ..user_space.feishu_authorization import permission_requirements

                personal = exc.error_code == 'FEISHU_USER_AUTH_REQUIRED'
                requirements = permission_requirements(self.agent,
                    identity='user' if personal else 'bot',
                    required_scopes=('im:chat:readonly',) if personal else ('im:message:readonly', 'im:chat:readonly'),
                    required_events=() if personal else ('im.message.receive_v1',),
                    official_api_docs=('https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/events/receive',))
                if not personal:
                    requirements['required_scopes_by_sender_type'] = {
                        'user': ['im:message.group_msg'], 'bot': ['im:message.group_msg.include_bot:read']}
                outcome.result_envelope['permission_requirements'] = requirements
            return outcome
        except GroupAuthorizationError as exc:
            return _error(str(exc), exc.error_code, metadata_only=metadata_only, exception_type=type(exc).__name__)
        except ScheduleDeliveryTargetUnauthorized as exc:
            return _error(str(exc), exc.error_code, metadata_only=metadata_only, exception_type=type(exc).__name__)
        except NoticePolicyError as exc:
            return _error(str(exc), "TOOL_INVALID_ARGUMENTS", next_action="请在 notice_policy 中填写布尔开关，例如 notify_on_failure=false。")
        except ScheduleValidationError as exc:
            return _error(str(exc), "SCHEDULER_INVALID_SCHEDULE", metadata_only=metadata_only, exception_type=type(exc).__name__)
        except SchedulerNotFoundError as exc:
            return _error(str(exc), "SCHEDULER_NOT_FOUND", metadata_only=metadata_only, exception_type=type(exc).__name__)
        except HostActorError as exc:
            from ..gateway_parts.schedule_diagnostics import schedule_authority_details
            current = getattr(self.agent, '_current_run_params', None)
            outcome = _error(str(exc), exc.error_code, metadata_only=metadata_only, exception_type=type(exc).__name__)
            outcome.result_envelope.update(schedule_authority_details(
                repository.owner, actor=getattr(current, 'host_channel_actor', None)))
            return outcome
        except SchedulerConflictError as exc:
            outcome = _error(str(exc), "SCHEDULER_CONFLICT", metadata_only=metadata_only, exception_type=type(exc).__name__,
                             next_action=exc.details.get("next_action", ""))
            if getattr(exc, "current_version", None) is not None:
                outcome.result_envelope["current_version"] = exc.current_version
            return outcome
        except OwnerQuotaExceeded as exc:
            return _error(str(exc), "OWNER_DISK_QUOTA_EXCEEDED", metadata_only=metadata_only, exception_type=type(exc).__name__)
        except OwnerQuotaUnavailable as exc:
            return _error(
                "owner 配额策略当前不可用，已拒绝写入",
                "OWNER_QUOTA_UNAVAILABLE",
                metadata_only=metadata_only,
                exception_type=type(exc).__name__,
            )
        except SchedulerStateError as exc:
            outcome = _error(
                str(exc), exc.error_code,
                effect_outcome=str(exc.details.get("effect_outcome") or ("not_started" if metadata_only else "unknown")),
                next_action=exc.details.get("next_action", ""),
                metadata_only=metadata_only,
                exception_type=type(exc).__name__,
            )
            outcome.result_envelope.update({key: exc.details[key] for key in (
                "asset_batch_pending", "next_action", "committed", "job_id",
            ) if key in exc.details})
            return outcome
        except (OSError, SchedulerRepositoryError, ValueError) as exc:
            # 存储异常可能发生在落盘期间，工具无法证明副作用是否已发生。
            from ..runtime_errors import compact_error_message

            safe_msg = (
                f"scheduler 只读查询失败（{type(exc).__name__}）"
                if metadata_only
                else compact_error_message(exc)
            )
            return _error(
                safe_msg,
                "SCHEDULER_UNAVAILABLE",
                effect_outcome="not_started" if metadata_only else "unknown",
                metadata_only=metadata_only,
                exception_type=type(exc).__name__,
                next_action="稍后用 schedule 重试；写操作结果未确认时先 get 核对是否已生效再决定是否重做，不要自己去修存储。",
            )
        except Exception as exc:  # noqa: BLE001 - 元数据查询的未知失败也不能回显自由文本
            if not metadata_only:
                raise
            return _error(
                f"scheduler 只读查询失败（{type(exc).__name__}）",
                "SCHEDULER_UNAVAILABLE",
                effect_outcome="not_started",
                metadata_only=True,
                exception_type=type(exc).__name__,
                next_action="稍后用 schedule 重试这次只读查询；仍失败就告诉用户监控暂时读不出来。",
            )

    # LLM: 元数据查询原样早返回；写入沿原CAS，成功后退出policy锁再补本工具结构化job的姓名展示，不改变权限或效果字段。
    # 函数用途: 执行查询和监控控制，投递目录与policy别名沿同一owner校验，旧诊断查询仍排除正文和名字。
    def _execute(self, repository, action: str, params: dict[str, object]) -> ToolHandlerOutcome:
        metadata_only = params.get("metadata_only", False) is True
        if action == "delivery_targets":
            return _success(action, {"delivery_targets": available_delivery_targets(self.agent)})
        if action == "status":
            facts = repository.runtime_snapshot()
            if getattr(getattr(self.agent, "home_paths", None), "owner_kind", "") == "group":
                jobs = _visible_jobs(self.agent, repository.list_jobs()[0])
                ids={job['job_id'] for job in jobs}
                runs=repository._valid_runs(repository._store_snapshot(readonly=True))[0]
                facts.update(active_jobs=sum(j["status"] == "active" for j in jobs), paused_jobs=sum(j["status"] == "paused" for j in jobs),
                    active_runs=sum(run['job_id'] in ids for run in runs),
                    schedule_kinds=sorted({rule['schedule']['kind'] for job in jobs for rule in job.get('rules') or [job]}))
            return _success(action, {"scheduler": facts})
        if action in {"search", "get"}:
            return _lookup_monitor(self.agent, repository, action, params, metadata_only)
        if action == "list":
            return _list_monitors(self.agent, repository, params, metadata_only)
        job_id = str(params.get("job_id") or "").strip()
        if action not in {"create"} and not job_id:
            return _error("job_id 必填", "TOOL_INVALID_ARGUMENTS")
        if action != "create" and not _visible_jobs(self.agent, [repository.get_job(job_id, include_deleted=action == 'delete')]):
            return _error("目标监控不属于当前发起人，已拒绝操作", "SCHEDULER_NOT_AUTHORIZED")
        actor = None
        if action not in {'create', 'history', 'execution', 'delete', 'cancel', 'takeover', 'recover'}:
            from .control import authorize_job
            current_job = repository.get_job(job_id)
            if self._host_authorizer is not None:
                self._host_authorizer(current_job, action)
            else:
                thread_id, _task = _conversation_scope(self.agent)
                actor = resolve_host_actor(self.agent, thread_id)
                authorize_job(repository, current_job, actor,
                    home_root=getattr(getattr(self.agent, 'home_paths', None), 'root', None),
                    agent=self.agent, operation=action, host_foreground_interactive=self._foreground_admin())
            if action == 'settle':
                return self._settle(repository, current_job, actor, params)
        if action == 'revert':
            if set(params) - {'action', 'job_id', 'expected_version', 'metadata_only', '__tool_call_id', '__run_scope'}:
                return _error('改回去只需要 job_id，其他参数都去掉。', 'TOOL_INVALID_ARGUMENTS')
            expected = _expected_version(params)
            if isinstance(expected, ToolHandlerOutcome):
                return expected
            current = repository.get_job(job_id)
            prepared = prepare_monitor_revert(self.agent, repository, current)
            if isinstance(prepared, ToolHandlerOutcome):
                return prepared
            patch, change = prepared
            with _monitor_work_guard(self.agent, 'update'):
                job = repository.update_job(job_id, patch=patch, expected_version=expected or current['version'],
                                            asset_change=change)
            return _with_creator_display(self.agent, _monitor_write_success(
                self.agent, repository, action, job, change.description, warn=True))
        if action == 'execution':
            from .control import inspect_monitor_execution
            thread_id, _task = _conversation_scope(self.agent)
            facts = inspect_monitor_execution(self.agent, repository, job_id,
                actor=resolve_host_actor(self.agent, thread_id))
            facts.pop("version")
            return _success(action, facts)
        if action == "history":
            statuses = _parse_statuses(params.get("status"), action="history")
            since = _parse_history_time_bound(params.get("since"), field_name="since")
            until = _parse_history_time_bound(params.get("until"), field_name="until")
            if since is not None and until is not None and since > until:
                raise ScheduleValidationError("history 过滤时间范围无效: since 不能晚于 until")
            raw_trigger = params.get("trigger")
            if raw_trigger is not None and not isinstance(raw_trigger, str):
                raise ScheduleValidationError("history.trigger 必须是字符串")
            trigger_filter = str(raw_trigger or "").strip()
            rows, errors = repository.history(
                job_id=job_id,
                limit=_limit(params),
                statuses=statuses,
                since=since,
                until=until,
                trigger=trigger_filter,
            )
            payload: dict[str, object] = {
                "job_id": job_id,
                "runs": [_run_projection(row, metadata_only=metadata_only) for row in rows],
                "load_error_codes": errors,
            }
            pending = _pending_history(self.agent, repository, job_id, statuses=statuses, since=since, until=until,
                                       trigger=trigger_filter, limit=_limit(params))
            if pending:
                payload["pending_runs"] = pending
            coverage = repository.last_history_coverage
            if coverage:
                payload["coverage"] = coverage
            return _success(action, payload)
        asset_input = None
        if action in {"create", "update"}:
            asset_input, params = _monitor_asset_input(action, params)
            if asset_input["allow_self_repair"] is not None:
                refusal = _self_repair_refusal(self.agent)
                if refusal is not None:
                    return refusal
        if asset_input is not None and "credential_targets" in params:
            # 先在群策略锁外核验，再把同一选择随监控提交。重放不接受新卡。
            targets = normalize_credential_targets(params["credential_targets"])
            existing = current_job if action == "update" else {}
            pin_cards = bool(params.get("pre_script", existing.get("pre_script")))
            bindings, report = _prepare_credential_targets(self.agent, targets, pin_cards=pin_cards)
            asset_input.update(credential_bindings=bindings, credential_report=report)
        prepared = prepare_event_sources(self.agent, params) if action in {'create', 'update'} else None
        # 查通讯录要联网，在群策略锁之外做；锁内只核对加急能不能做到并写账。
        given = extras_from_params(params) if action in {'create', 'update', 'update_delivery'} else {}
        extras = merged_extras(self.agent, given, current_job.get("delivery_extras") if action != "create" else None) if given else None
        with _monitor_work_guard(self.agent, action):
            if action == "create":
                outcome = self._create(repository, params, prepared, asset_input, extras)
            else:
                outcome = self._mutate_existing(repository, action, params, prepared, asset_input, extras, actor=actor)
        return _with_creator_display(self.agent, outcome)

    def _settle(self, repository, job, actor, params):
        from ..assets.asset_dependents import unattended_run
        from ..runtime_context import current_subagent_run_id

        current = getattr(self.agent, '_current_run_params', None)
        if (self._host_authorizer is not None or not _FOREGROUND_SCOPE_ALLOWED.get() or current is None
                or unattended_run(current) or current_subagent_run_id(self.agent)
                or actor != getattr(current, 'host_channel_actor', None)):
            return _error("只能在本人直接对话中确认这一轮，未记录、未重做。", "SCHEDULER_NOT_AUTHORIZED",
                          next_action="等待本人在会话中决定，不要自动重试。")
        decision = params.get('decision')
        number, run_id = params.get('occurrence_number'), params.get('run_id', '')
        if not isinstance(decision, str) or decision not in SETTLE_WORDS:
            return _error("settle 需要本人决定：decision 填 done、not_done 或 redo。", "TOOL_INVALID_ARGUMENTS")
        if (('occurrence_number' in params and (type(number) is not int or number < 1))
                or ('run_id' in params and (not isinstance(run_id, str) or not run_id.strip() or number is not None))):
            return _error("请用提醒中的 run_id，或从 1 开始的 occurrence_number，不能同时提供。", "TOOL_INVALID_ARGUMENTS")
        facts = settle_monitor_occurrence(self.agent, repository, job, decision, number, actor=actor,
                                          channel=actor.channel if actor else 'local', run_id=run_id)
        if not facts['ok']:
            return _error(facts['text'], facts['error_code'], next_action=facts['text'])
        return _success('settle', {'job_id': job['job_id'], **facts})

    # LLM: 已核原 job/creator 后才持群新工作门；写入沿原 CAS，未知编号不触发 provider 查询或泄露其它 owner。
    # 函数用途: 执行已授权监控变更；显式整体通知更新清除旧规则覆盖，只改未来策略，不重置执行统计。
    def _mutate_existing(self, repository, action, params, prepared, asset_input=None, extras=None, *, actor):
        job_id = str(params.get('job_id') or '').strip()
        if action == "run_now":
            from .control import reserve_requested_run
            run = reserve_requested_run(self.agent, repository, job_id, rule_id=str(params.get("rule_id") or ""))
            return _success(action, {"run": _run_projection(run),
                                     "message": "已预约一轮，等待调度，尚未开始。用 execution 查看当前轮。"})
        expected_version = _expected_version(params)
        if isinstance(expected_version, ToolHandlerOutcome):
            return expected_version
        if action == "pause":
            from .control import pause_monitor
            job = pause_monitor(repository, job_id, expected_version, actor)
        elif action == "resume":
            job = repository.resume_job(job_id, expected_version=expected_version)
        elif action in {'delete', 'takeover', 'cancel', 'recover'}:
            return self._control_existing(repository, action, job_id, expected_version)
        else:
            patch = self._update_patch(repository, job_id, params, prepared)
            if isinstance(patch, ToolHandlerOutcome):
                return patch
            if extras is not None:
                patch["delivery_extras"] = extras
            if extras is not None or "delivery" in patch:
                current = repository.get_job(job_id)
                before = (current.get("delivery_extras") or {}).get("urgent")
                kinds = before if extras is None else extras.get("urgent")
                require_ringable(self.agent, patch.get("delivery") or normalize_delivery(current.get("delivery")), current,
                                 kinds, asked=kinds != before)
            change = _update_asset_change(asset_input) if action == "update" else None
            if not patch and not (change is not None and (change.description or change.allow_self_repair is not None)):
                return _error("update 至少需要一个可修改字段", "TOOL_INVALID_ARGUMENTS")
            if "delivery" in patch and "rules" not in patch and (action == "update_delivery"
                    or "delivery_policy" in params or "notify_mode" in params):
                from .monitor_state import _RUNTIME_FIELDS
                current = repository.get_job(job_id)
                if current.get("rules"):
                    patch["rules"] = [{key: value for key, value in rule.items()
                        if key not in _RUNTIME_FIELDS and key != "delivery"} for rule in current["rules"]]
            receipt = {}
            if not patch and change.allow_self_repair is None:
                set_monitor_description(repository, job_id, change.description, by_kind="agent",
                                        change_summary="仅更新描述", expected_version=expected_version)
                job = repository.get_job(job_id)
            else:
                job = repository.update_job(
                    job_id,
                    patch=patch,
                    expected_version=expected_version,
                    asset_change=change,
                    receipt=receipt,
                )
            if change is not None:
                return _monitor_write_success(self.agent, repository, action, job, change.description,
                                              warn=asset_input["present"], cleared=receipt.get('credential_targets_cleared', False),
                                              credential_report=asset_input.get("credential_report"))
        return _success(action, {"job": _job_projection(job, agent=self.agent)})

    # LLM: 原 tool actor 与命令共用控制服务；不可从参数替换收件人、身份或取消范围，仍由原 job CAS 验证。
    # 函数用途: 执行删除、当前取消、恢复核对和未来通知接管，返回原账本准确事实。
    def _control_existing(self, repository, action, job_id, expected_version):
        from .control import cancel_monitor, delete_monitor, recover_monitor, takeover_notifications
        thread_id, _task = _conversation_scope(self.agent)
        actor = resolve_host_actor(self.agent, thread_id)
        if action == 'recover':
            return _success(action, recover_monitor(self.agent, repository, job_id, expected_version, actor=actor,
                host_foreground_interactive=self._foreground_admin()))
        if action in {'delete', 'cancel'}:
            handler = delete_monitor if action == 'delete' else cancel_monitor
            facts = handler(self.agent, repository, job_id, expected_version, actor=actor,
                host_foreground_interactive=self._foreground_admin())
            return _success(action, {**facts, 'job': _job_projection(facts['job'], agent=self.agent)})
        job = takeover_notifications(self.agent, repository, job_id, expected_version, actor)
        return _success(action, {'job': _job_projection(job, agent=self.agent)})

    # LLM: 锁外事件证明与锁内群授权仍守原门；job source沿原ExecutionOrigin/typed actor规范，工作任务编号仅作原执行审计。
    # 函数用途: 保存原聊天来源与后台位置，认证目标在创建线程前验证；非法策略不留下空后台线程。
    def _create(self, repository, params: dict[str, object], prepared, asset_input, extras) -> ToolHandlerOutcome:
        description = asset_input["description"]
        name = str(params.get("name") or "").strip()
        prompt = str(params.get("prompt") or "").strip()
        if not name or not prompt or not str(params.get("schedule_kind") or "").strip():
            return _error("create 必须提供 name、prompt、schedule_kind", "TOOL_INVALID_ARGUMENTS")
        pre_fields, pre_err = _prepare_create_pre_script(self.agent, params)
        if pre_err is not None:
            return pre_err
        thread_id, source_task_id = _conversation_scope(self.agent)
        if not thread_id:
            return _error(
                "当前请求没有可信 conversation_thread_id，已拒绝猜测会话",
                "SCHEDULER_THREAD_REQUIRED",
            )
        skill_refs = _skill_refs(self.agent, params.get("skill_ids"))
        if isinstance(skill_refs, ToolHandlerOutcome):
            return skill_refs
        current = time.time()
        schedule = prepared.schedule or _schedule_from_params(self.agent, params, now=current)
        execution = validate_execution_for_agent(self.agent, params.get("execution"))
        policy = normalize_policy(params.get("policy"))
        requested_delivery = delivery_from_params(params)
        delivery = validate_delivery_targets(self.agent, creation_delivery(self.agent, thread_id, requested_delivery))
        from .execution_policy import schedule_execution_thread, schedule_source_thread_id

        source_thread_id = schedule_source_thread_id(self.agent, thread_id)
        creator = _creator_identity(self.agent, thread_id)
        if extras is not None:
            require_ringable(self.agent, delivery, {"source_thread_id": source_thread_id, "creator": creator},
                             extras.get("urgent"), asked=True)
        source_request_id = _source_request_id(self.agent, params)
        # 请求号重放（含升级前发出的同一工具调用）照旧返回原监控，不受描述必填影响。
        replayed, _candidates = monitor_create_precheck(
            repository, source_request_id=source_request_id, source_thread_id=source_thread_id, creator=creator,
            guard=None, now=current, check_recent=False)
        if not replayed and not (isinstance(description, str) and description.strip()):
            raise AssetDescriptionError("ASSET_DESCRIPTION_STALE",
                                        "create 必须同时提供 description：给人看的简明说明（做什么、何时、通知谁），最多 4000 字")
        business_context = capture_business_context(self.agent)
        thread_id = schedule_execution_thread(self.agent, thread_id, source_request_id)
        job, deduped = repository.create_job(
            SchedulerJobCreateRequest(
                name=name,
                prompt=prompt,
                thread_id=thread_id,
                source_task_id=source_task_id,
                business_context=business_context,
                schedule=schedule,
                misfire_grace_seconds=_optional_int(params.get("misfire_grace_seconds")),
                skill_refs=skill_refs,
                source_request_id=source_request_id,
                source_thread_id=source_thread_id,
                now=current,
                policy=policy,
                notice_policy=params.get("notice_policy"),
                execution=execution,
                delivery=delivery,
                delivery_extras=extras,
                creator=creator,
                asset_change=MonitorAssetChange(description=description, allow_self_repair=asset_input["allow_self_repair"],
                                                credential_bindings=asset_input.get("credential_bindings")),
                credential_targets=params.get("credential_targets"),
                **pre_fields,
            )
        )
        outcome = _monitor_write_success(self.agent, repository, "create", job, description, warn=not deduped,
                                         credential_report=asset_input.get("credential_report"))
        payload = json.loads(outcome.output)
        payload["deduplicated"] = deduped
        if not deduped and requested_delivery is None and job["delivery"]["mode"] == "local":
            hint = "普通结果只留档，不会发回当前聊天。必须告诉用户这一点，并按 settings_summary 说明通知设置。"
            payload = {"hint": hint, **payload}
            if extras is None and "notice_policy" not in params:
                payload["hint"] += "仅当用户要求发回时再调 schedule 的 next_call。"
                payload["next_call"] = {"action": "update", "job_id": job["job_id"], "delivery": {"mode": "origin"}}
        return replace(outcome, output=json.dumps(payload, ensure_ascii=False))

    # LLM: 只更新显式字段，事件来源使用同次锁外网络预检；已预留run保持原冻结策略，写入仍持原群权限锁。
    # 函数用途: 组装监控更新 patch，并在原 CAS 前校验目标、执行策略与前置脚本存在性。
    def _update_patch(self, repository, job_id: str, params: dict[str, object], prepared) -> dict[str, object] | ToolHandlerOutcome:
        patch: dict[str, object] = {}
        for key in ("name", "prompt", "misfire_grace_seconds", "policy", "notice_policy", "execution", "credential_targets"):
            if key in params:
                patch[key] = params[key]
        if "pre_script" in params or "pre_script_inputs" in params:
            pre_patch, pre_err = _prepare_update_pre_script(self.agent, repository, job_id, params)
            if pre_err is not None:
                return pre_err
            patch.update(pre_patch)
        for key in ("policy", "execution"):
            if isinstance(patch.get(key), dict):
                patch[key] = _kept_settings(repository.get_job(job_id).get(key), patch[key])
        delivery = delivery_from_params(params)
        if delivery is not None:
            patch["delivery"] = validate_delivery_targets(self.agent, delivery)
        if "execution" in patch:
            patch["execution"] = validate_execution_for_agent(self.agent, patch["execution"])
        if "skill_ids" in params:
            refs = _skill_refs(self.agent, params.get("skill_ids"))
            if isinstance(refs, ToolHandlerOutcome):
                return refs
            patch["skill_refs"] = refs
        schedule_keys = {
            "schedule_kind",
            "at",
            "after_seconds",
            "every_seconds",
            "anchor_at",
            "cron",
            "timezone",
            "event_source",
        }
        if any(key in params for key in schedule_keys):
            if not str(params.get("schedule_kind") or "").strip():
                return _error(
                    "修改执行时间时必须同时提供完整 schedule_kind 及对应参数",
                    "TOOL_INVALID_ARGUMENTS",
                )
            patch["schedule"] = prepared.schedule or _schedule_from_params(self.agent, params, now=time.time())
        return patch


# 函数用途: 更新时只改提到的几项，没提到的照旧；不然改一项会把以前定的超时、连败暂停和固定模型都清掉。
def _kept_settings(saved: object, change: dict[str, object]) -> dict[str, object]:
    kept = dict(saved or {})
    if "model_policy" in change:
        kept.pop("profile_id", None)
    merged = {**kept, **change}
    if isinstance(kept.get("on_failure"), dict) and isinstance(change.get("on_failure"), dict):
        merged["on_failure"] = {**kept["on_failure"], **change["on_failure"]}
    return merged


def _normalize_pre_script_values(script_id: object, inputs: object = None) -> dict[str, object]:
    from .repository import normalize_pre_script

    return normalize_pre_script(script_id, inputs)


def _validate_owner_pre_script_exists(agent: object, raw_script_id: object) -> tuple[str, ToolHandlerOutcome | None]:
    if raw_script_id is None or raw_script_id == "":
        return "", None
    if not isinstance(raw_script_id, str) or not raw_script_id.strip():
        return "", _error("pre_script 必须是固定脚本 ID 字符串", "TOOL_INVALID_ARGUMENTS")
    script_id = raw_script_id.strip()
    owner_home = getattr(getattr(agent, "home_paths", None), "owner_home_dir", None)
    if owner_home is None:
        return "", _error(f"没有名为 {script_id} 的固定脚本，请先用 scripts save 保存。", "SCHEDULER_PRE_SCRIPT_NOT_FOUND")
    from ..assets.script_store import ScriptStore

    try:
        record = ScriptStore(owner_home).get_script(script_id)
    except ValueError:
        record = None
    if record is None:
        return "", _error(f"没有名为 {script_id} 的固定脚本，请先用 scripts save 保存。", "SCHEDULER_PRE_SCRIPT_NOT_FOUND")
    return script_id, None


def _prepare_create_pre_script(agent: object, params: dict[str, object]) -> tuple[dict[str, object], ToolHandlerOutcome | None]:
    if "pre_script" not in params and "pre_script_inputs" not in params:
        return {}, None
    script_id, err = _validate_owner_pre_script_exists(agent, params.get("pre_script"))
    if err is not None:
        return {}, err
    raw_inputs = params.get("pre_script_inputs")
    if not script_id:
        if raw_inputs not in (None, {}):
            return {}, _error("设置 pre_script_inputs 时必须同时提供 pre_script", "TOOL_INVALID_ARGUMENTS")
        return {}, None
    normalized = _normalize_pre_script_values(script_id, raw_inputs)
    return normalized, None


def _prepare_update_pre_script(
    agent: object, repository, job_id: str, params: dict[str, object]
) -> tuple[dict[str, object], ToolHandlerOutcome | None]:
    patch: dict[str, object] = {}
    has_script = "pre_script" in params
    has_inputs = "pre_script_inputs" in params
    script_id = ""
    if has_script:
        script_id, err = _validate_owner_pre_script_exists(agent, params.get("pre_script"))
        if err is not None:
            return {}, err
        patch["pre_script"] = script_id
        if not script_id and has_inputs and params.get("pre_script_inputs") not in (None, {}):
            return {}, _error("清空 pre_script 时不能同时设置 pre_script_inputs", "TOOL_INVALID_ARGUMENTS")
    if has_inputs:
        raw_inputs = params.get("pre_script_inputs")
        effective_script = script_id if has_script else str(repository.get_job(job_id).get("pre_script") or "").strip()
        if raw_inputs is not None and not effective_script:
            return {}, _error("设置 pre_script_inputs 前请先设置 pre_script", "TOOL_INVALID_ARGUMENTS")
        if effective_script:
            normalized = _normalize_pre_script_values(effective_script, raw_inputs)
            patch["pre_script_inputs"] = normalized["pre_script_inputs"]
        else:
            patch["pre_script_inputs"] = None
    elif has_script and script_id:
        _normalize_pre_script_values(script_id, None)
    return patch, None


# LLM: 原 owner/creator 校验后才取群能力；查/停/取消/删除不申请新建许可，策略锁覆盖真正副作用。
# 函数用途: 更新通知也受原群监控能力门约束，避免新动作绕过群授权。
def _monitor_work_guard(agent, action):
    if action in {'create', 'update', 'update_delivery', 'resume', 'run_now'} and getattr(getattr(agent, 'home_paths', None), 'owner_kind', '') == 'group':
        return group_capability_guard(agent, 'monitors.create', thread_id=_conversation_scope(agent)[0])
    return nullcontext()


# LLM: 事件来源只接受准确消息引用并由宿主核验；普通定时保持原时间合同，不能混用两类参数。
# 函数用途: 生成原调度计划，事件订阅不根据文字或名字推断来源。
def _schedule_from_params(
    agent: object, params: dict[str, object], *, now: float
) -> dict[str, object]:
    if params.get('schedule_kind') == 'event_source':
        if any(params.get(key) not in (None, '') for key in ('at', 'after_seconds', 'every_seconds', 'anchor_at', 'cron', 'timezone')):
            raise ScheduleValidationError('事件订阅不能同时填写定时参数。')
        return schedule_from_event_input(agent, params.get('event_source'))
    if 'event_source' in params:
        raise ScheduleValidationError('event_source 需要 schedule_kind=event_source。')
    config = getattr(agent, "config", None)
    at = params.get("at")
    after_seconds = params.get("after_seconds")
    if after_seconds not in (None, ""):
        if str(params.get("schedule_kind") or "").strip().lower() != "at":
            raise ScheduleValidationError("after_seconds requires schedule_kind=at")
        if at not in (None, ""):
            raise ScheduleValidationError("at and after_seconds cannot be used together")
        if isinstance(after_seconds, bool) or not isinstance(after_seconds, int):
            raise ScheduleValidationError("after_seconds must be an integer")
        relative_seconds = after_seconds
        if not 1 <= relative_seconds <= 31_622_400:
            raise ScheduleValidationError("after_seconds must be between 1 and 31622400")
        at = now + relative_seconds
    elif str(params.get("schedule_kind") or "").strip().lower() == "at" and not isinstance(
        at, str
    ):
        raise ScheduleValidationError("at must be a future absolute ISO-8601 string")
    return build_schedule(
        kind=params.get("schedule_kind"),
        at=at,
        every_seconds=params.get("every_seconds"),
        anchor_at=params.get("anchor_at"),
        cron=params.get("cron"),
        timezone_name=params.get("timezone"),
        default_timezone=str(getattr(config, "timezone", "") or ""),
        now=now,
    )


def _conversation_scope(agent: object) -> tuple[str, str]:
    current = getattr(agent, "_current_run_params", None)
    attrs = getattr(current, "task_attributes", None) if current is not None else None
    thread_id = (
        str(attrs.get("conversation_thread_id") or "").strip() if isinstance(attrs, dict) else ""
    )
    task_id = (
        str(attrs.get("conversation_task_id") or "").strip() if isinstance(attrs, dict) else ""
    ) or str(getattr(current, "task_id", "") or "").strip()
    if thread_id:
        return thread_id, task_id
    store = getattr(agent, "conversation_store", None)
    if not task_id or store is None:
        return "", task_id
    thread, error = store.tasks.thread_for_report(task_id)
    return (
        str(getattr(thread, "thread_id", "") or "") if error is None and thread else ""
    ), task_id


# LLM: 定时任务从当前权限快照固定引用；能力包保存完整激活身份，不能在后台启动时只按包名重新选择。
# 函数用途: 把用户选择的公开 Skill 或能力包规范化为原调度记录里的版本引用。
def _skill_refs(agent: object, raw: object) -> list[dict[str, str]] | ToolHandlerOutcome:
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        return _error("skill_ids 必须是数组", "TOOL_INVALID_ARGUMENTS")
    requested = [str(value or "").strip() for value in raw]
    try:
        resolve_snapshot = getattr(agent, "_scheduler_skill_snapshot", None)
        snapshot = resolve_snapshot(tuple(requested)) if callable(resolve_snapshot) else agent.current_skill_snapshot()
    except Exception as exc:
        return _error(f"无法读取 Skill 快照: {exc}", "SCHEDULER_SKILL_SNAPSHOT_UNAVAILABLE")
    refs: list[dict[str, str]] = []
    seen: set[str] = set()
    missing: list[str] = []
    for reference in requested:
        entry = snapshot.resolve_reference(reference) if reference else None
        if entry is None:
            missing.append(reference)
        elif entry.stable_id not in seen:
            refs.append(entry.to_ref())
            seen.add(entry.stable_id)
    if missing:
        return _error(
            "当前 owner 不可用或已禁用的 Skill: " + ", ".join(missing),
            "SCHEDULER_SKILL_NOT_AVAILABLE",
        )
    return refs


def _restore_definition(agent, saved, current):
    result = dict(saved)
    target = saved.get('execution_target')
    if target and not same_definition_value(target, current.get('execution_target')):
        from .execution_policy import resolve_execution_target

        ref = {key: target[key] for key in ('kind', 'asset_id', 'input_ref') if key in target}
        result['execution_target'], _ = resolve_execution_target(agent, ref)
    schedule = saved.get('schedule') or {}
    if schedule.get('kind') == 'event_source' and schedule != current.get('schedule'):
        source = schedule['source']
        event = {key: schedule[key] for key in ('min_interval_seconds', 'max_batch_events')}
        event['source_message_ids'] = [p['source_message_id'] for p in source['proofs']]
        result['schedule'] = schedule_from_event_input(agent, event)
        if result['schedule']['source'] != source:
            raise MonitorAssetInputError('EVENT_SOURCE_SCOPE_UNVERIFIED', '旧订阅的授权来源已改变，请重新选择来源消息。')
    if 'execution' in saved and saved['execution'] != current.get('execution'):
        result['execution'] = validate_execution_for_agent(agent, saved['execution'])
    return result


def prepare_monitor_revert(agent, repository, job):
    rows, _ = prior_monitor_snapshots(repository, job, None)
    if not rows:
        return _error('这个监控没有更早的逻辑修改可以恢复。', 'SCHEDULER_NO_EARLIER_CHANGE')
    snapshot = rows[-1]
    saved = snapshot['logic']
    restore_single = saved['rules'] is None and bool(job.get('rules'))
    patch = {}
    # 上一版把目标写在前像顶层。更早的前像没有可证明的授权，不能沿用当前绑定。
    patch['credential_targets'] = saved.get('credential_targets', snapshot.get('credential_targets', []))
    if saved['rules'] is None:
        definition = {key: saved.get(key) for key in ('prompt', 'schedule', 'execution_target', 'precheck', 'postcheck')}
        if 'pre_script' in saved or job.get('pre_script'):
            saved_pre = str(saved.get('pre_script') or '').strip()
            if saved_pre:
                _, pre_err = _validate_owner_pre_script_exists(agent, saved_pre)
                if pre_err is not None:
                    return pre_err
                definition['pre_script'] = saved_pre
                definition['pre_script_inputs'] = saved.get('pre_script_inputs') or {}
            else:
                definition['pre_script'] = ''
                definition['pre_script_inputs'] = None
        if restore_single:
            definition['execution'] = snapshot['single_execution']
        patch.update(_restore_definition(agent, definition, job))
        policy = snapshot['single_policy'] if restore_single else job.get('policy')
        patch['policy'] = {**(policy or {}), **saved['failure_policy']}
    else:
        live = {r['id']: r for r in job.get('rules', [])}
        rules = []
        for rule in saved['rules']:
            current = live.get(rule['id'], {})
            saved_display = (snapshot.get('rule_display') or {}).get(rule['id']) or {}
            # 规则名随逻辑一起回到改前；通知目标不属于逻辑修改，沿用当前设置。
            display = ({'name': saved_display.get('name') or current.get('name'), 'delivery': current.get('delivery')}
                       if current else snapshot['rule_display'][rule['id']])
            rules.append({**display, **_restore_definition(agent, rule, current)})
        patch['rules'] = rules
    if saved['skill_refs'] != job.get('skill_refs'):
        refs = _skill_refs(agent, [r['stable_id'] for r in saved['skill_refs'] or []])
        if not isinstance(refs, list):
            return refs
        patch['skill_refs'] = refs
    description = description_view(snapshot['description'])['text']
    if not description:
        definition = {**job, **saved, **patch}
        description = monitor_description_from_definition(definition)
    change = MonitorAssetChange(description=description, require_description=True, change_summary='恢复上一次修改前的监控逻辑',
        restore_single=restore_single, reverted_revision=snapshot['revision'],
        credential_bindings=saved.get('credential_bindings'))
    return patch, change


def _expected_version(params: dict[str, object]) -> int | None | ToolHandlerOutcome:
    value = params.get("expected_version")
    if value in (None, ""):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return _error("expected_version 必须是正整数", "TOOL_INVALID_ARGUMENTS")
    return (
        parsed if parsed > 0 else _error("expected_version 必须是正整数", "TOOL_INVALID_ARGUMENTS")
    )


def _optional_int(value: object) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise ScheduleValidationError("misfire_grace_seconds must be an integer")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ScheduleValidationError("misfire_grace_seconds must be an integer") from exc


def _lookup_monitor(agent, repository, action, params, metadata_only):
    job_id = str(params.get("job_id") or "").strip()
    name = str(params.get("name") or "").strip()
    query = str(params.get("query") or "").strip()
    if action == "get" and job_id:
        if name or query:
            return _error("get 请只填 job_id 或 name，避免查到不同监控。", "TOOL_INVALID_ARGUMENTS",
                          metadata_only=metadata_only)
        visible = _visible_jobs(agent, [repository.get_job(job_id)])
        if not visible:
            return _error("目标监控不可见，已拒绝读取。", "SCHEDULER_NOT_AUTHORIZED", metadata_only=metadata_only)
        job = visible[0]
    else:
        if not (name or query) or (name and query):
            return _error("按全名传 name，按关键词用 search 传 query，二选一。get 也可只传 job_id。",
                          "TOOL_INVALID_ARGUMENTS", metadata_only=metadata_only)
        # 同名判断先于排名和分页。旧记录读不全时不能把未匹配说成不存在。
        rows, errors = repository.list_jobs()
        visible = _visible_jobs(agent, rows)
        key = name or query
        matches = [row for row in visible if key in (row["name"], row.get("alias"), row["job_id"])]
        if action == "search" or len(matches) != 1 or errors:
            payload = _monitor_matches(repository, params, matches, visible, errors, key,
                                       fuzzy=action == "search" and not name, metadata_only=metadata_only)
            return _success(action, payload)
        job = matches[0]

    active_runs, run_errors = repository.active_runs_by_job()
    detail = _with_monitor_detail(repository, job, _job_projection(
        job, agent=agent, metadata_only=metadata_only, active_run=active_runs.get(str(job["job_id"])),
    ), include_history=True, metadata_only=metadata_only)
    if not metadata_only:
        from .monitor_attention import open_occurrences

        _label_job_targets(detail)
        if pending := open_occurrences(job):
            detail['unsettled'] = [
                {'occurrence_number': i, 'run_id': item['scheduler_run_id'], 'at': iso_from_timestamp(item['at'])}
                for i, item in enumerate(pending, 1)]
    return _success(action, {"found": True, "job": detail, "load_error_codes": run_errors})


def _monitor_matches(repository, params, matches, visible, errors, key, *, fuzzy, metadata_only):
    payload = {"found": bool(matches) if matches or not errors else None, "load_error_codes": errors}
    if errors:
        payload["message"] = "部分监控无法读取，未查全。请告知用户，稍后再查。"
    elif not matches:
        target = "该标识" if metadata_only else f"「{key}」"
        payload["message"] = (f"已查遍当前用户可见的全部监控，没有与{target}完全匹配的监控。"
                              "点名查有无或上次运行时请停止查询，直接告诉用户没有，不查脚本、文件或其他会话。")
    elif len(matches) > 1:
        payload["message"] = "有多个监控匹配，请先确认目标，再按 job_id 查询。"
    else:
        payload["message"] = "已找到监控。查上次结果用 history，传该 job_id 和 limit=1。"

    if fuzzy and not matches:
        jobs, page = _search_monitors(repository, visible, key, params)
        if page["total"]:
            payload["message"] += "下列仅为关键词匹配，点名查询时不列举。"
            payload["match_kind"] = "keyword"
    else:
        rows, page = asset_page(matches, params)
        fields = ("job_id", "alias", "status") if metadata_only else ("job_id", "alias", "name", "status")
        jobs = [{field: row.get(field) for field in fields} for row in rows]
        if matches:
            payload["match_kind"] = "name"
    return {**payload, **page, "jobs": jobs}


def _search_monitors(repository, jobs, query, params):
    from ..capability.router import CapabilityCard, rank_cards

    blocks = read_description_blocks(repository.root, [str(job["job_id"]) for job in jobs], owner=repository.owner)
    cards = [CapabilityCard(
        id=str(job["job_id"]), kind="monitor", name=str(job.get("name") or job["job_id"]),
        description=description_view(blocks.get(str(job["job_id"])))["text"] or str(job.get("prompt") or "")[:400],
        keywords=[str(job.get("alias") or "")]) for job in jobs]
    status = {str(job["job_id"]): str(job.get("status") or "") for job in jobs}
    hits, page = asset_page(rank_cards(query, cards), params)
    return [{"job_id": hit.card.id, "alias": hit.card.keywords[0], "name": hit.card.name,
             "status": status[hit.card.id], "description": hit.card.description[:200], "score": round(hit.score, 1)}
            for hit in hits], page


def _limit(params: dict[str, object]) -> int:
    try:
        return max(1, min(int(params.get("limit") or 50), 200))
    except (TypeError, ValueError):
        return 50


def _source_request_id(agent: object, params: dict[str, object]) -> str:
    current = getattr(agent, "_current_run_params", None)
    request_id = str(getattr(current, "request_id", "") or "").strip()
    call_id = str(params.get("__tool_call_id") or "").strip()
    return ":".join(item for item in (request_id, call_id) if item)


# 函数用途: 拆分并规范化一次 create/update 的监控资产输入，返回(资产输入, 去掉这些键后的参数)。
def _monitor_asset_input(action: str, params: dict[str, object]) -> tuple[dict[str, object], dict[str, object]]:
    cleaned = {key: value for key, value in params.items()
               if key not in {"description", "allow_self_repair"}}
    if "notice_policy" in cleaned:
        cleaned["notice_policy"] = notice_switch_patch(cleaned["notice_policy"])
    allow_self_repair = params.get("allow_self_repair")
    if allow_self_repair is not None and type(allow_self_repair) is not bool:
        raise MonitorAssetInputError("TOOL_INVALID_ARGUMENTS", "allow_self_repair 必须是 true 或 false")
    description = params.get("description")
    if description is not None:
        # 只校验类型、非空与 4000 字上限，结果不落盘；真正写入在原仓库写锁内。
        apply_description(None, description, by_kind="agent")
    asset_input = {
        "description": description,
        "allow_self_repair": allow_self_repair,
        "present": description is not None or allow_self_repair is not None,
    }
    return asset_input, cleaned


# LLM: 工具 update 一律开启 R2；描述为空视为未提供，由仓库写锁内按改前改后的逻辑投影裁决。
# 函数用途: 把 update 的资产输入转成仓库写事务使用的变更值。
def _update_asset_change(asset_input: dict[str, object] | None) -> MonitorAssetChange:
    asset_input = asset_input or {}
    return MonitorAssetChange(description=asset_input.get("description"), require_description=True,
                              allow_self_repair=asset_input.get("allow_self_repair"),
                              credential_bindings=asset_input.get("credential_bindings"))


# LLM: 开关只能由用户本人决定：用户在场的会话轮直接放行（不要求引用原话）；无人值守轮或没有绑定运行一律拒绝。
# 函数用途: 放行返回 None，否则返回拒绝结果（未写入）。
def _self_repair_refusal(agent) -> ToolHandlerOutcome | None:
    from ..assets.asset_dependents import unattended_run

    params = getattr(agent, "_current_run_params", None)
    if params is not None and not unattended_run(params):
        return None
    return _error("这是无人值守轮次（监控轮次、后台任务或修复唤醒），不能改 allow_self_repair，未写入。",
                  "ASSET_CHANGE_APPROVAL_REQUIRED",
                  next_action="allow_self_repair 只能由用户本人决定：把想开或关的理由写进本轮结果告诉用户，等用户在会话里要求后再改。")


# LLM: R2 拒绝没有副作用；提示只说明补描述，不要求用户确认。
# 函数用途: 返回 ASSET_DESCRIPTION_STALE/INVALID 的下一步说明。
def _description_next_action() -> str:
    return ("在同一次 create/update 里带上修改后的完整 description（做什么、何时、怎么判断、通知谁，最多 4000 字）后重试；"
            "描述由 agent 维护，不需要用户确认；只改名称或通知不需要 description。")


def _list_monitors(agent, repository, params, metadata_only):
    statuses = _parse_statuses(params.get("status"), action="list")
    jobs, errors = repository.list_jobs()
    # 只改变工具展示。轮次推进会改变下次运行时间，用稳定标识排序避免翻页重复、漏读。
    groups = {}
    for job in _visible_jobs(agent, jobs):
        if statuses and job["status"] not in statuses:
            continue
        event = any(row["schedule"]["kind"] == "event_source" for row in job.get("rules") or (job,))
        groups.setdefault((job["status"], event), []).append(job)
    for group in groups.values():
        group.sort(key=lambda job: job["job_id"])
    batches = zip_longest(*(groups[key] for key in sorted(groups)))
    ordered = [job for batch in batches for job in batch if job is not None]
    selected, page = asset_page(ordered, params, max_limit=50)
    active_runs, run_errors = repository.active_runs_by_job()
    blocks = read_description_blocks(repository.root, [job["job_id"] for job in selected], owner=repository.owner)
    rows = []
    # 大量长名称、中文说明和旧规则也要留在单次工具输出预算内，详情按 job_id 读取。
    remaining = 24_000
    for job in selected:
        key = job["job_id"]
        row = _monitor_list_row(job, blocks.get(key), active_runs.get(key), metadata_only)
        remaining -= len(json.dumps(row, ensure_ascii=False).encode("utf-8")) + 2
        if rows and remaining < 0:
            page = asset_page_info(len(ordered), page["offset"], len(rows))
            break
        rows.append(row)
    return _success("list", {**page, "jobs": rows, "load_error_codes": list(dict.fromkeys([*errors, *run_errors]))})


def _monitor_list_row(job, block, active_run, metadata_only):
    rules = job.get("rules") or []
    state = rules[0] if len(rules) == 1 else job
    fields = monitor_list_fields(job, block)
    row = {
        "job_id": job["job_id"], "alias": job.get("alias", job["job_id"]), "status": job["status"],
        "definition_generation": job.get("definition_generation") or fields["logic_version"],
        "schedule": {k: v for k, v in (job.get("schedule") or {}).items()
                     if k in {"kind", "every_seconds", "at", "expression", "timezone"}},
        "next_run_at": iso_from_timestamp(job.get("next_run_at")),
        "last_run_status": state.get("last_run_status") or "",
        "pre_script_enabled": bool(job.get("pre_script")),
    }
    if not metadata_only:
        row.update(name=job["name"], prompt_preview=str(job.get("prompt") or "")[:60],
                   creator_display=job["creator_display"])
        if notice := extras_text(job):
            row["notice_summary"] = notice
        fields["description"] = fields["description"][:80]
    else:
        del fields["description"]
    row.update(fields)
    if reason := origin_problem(job):
        row["last_error_message"] = reason
    if active_run:
        row["current_run"] = {key: active_run.get(key) for key in ("run_id", "status", "error_code", "delivery_status")}
        row["current_run"]["started_at"] = iso_from_timestamp(active_run.get("started_at"))
    if rules:
        row.update(rules_read_only=True, rules_note=RULES_DEPRECATED_MESSAGE, rule_count=len(rules),
                   rules=[{"id": rule["id"], "enabled": rule.get("enabled", True), "kind": rule["schedule"]["kind"]}
                          for rule in rules[:3]])
        if len(rules) > 3:
            row["rules_hint"] = "仅预览前三条，全部规则用 get(job_id) 查看。"
    return row


# LLM: 只读一个描述旁路文件；纯元数据模式只补逻辑版本和描述版本两个数字。
# 函数用途: 给 get/create/update 的监控投影补描述与逻辑版本字段。
def _with_monitor_detail(repository, job: dict[str, object], projection: dict[str, object], *, include_history: bool,
                         metadata_only: bool = False) -> dict[str, object]:
    block = read_description_block(repository.root, str(job["job_id"]), owner=repository.owner)
    if metadata_only:
        projection.update(logic_version=monitor_logic_version(job), description_revision=description_view(block)["revision"])
        return projection
    projection.update(monitor_detail_fields(job, block, include_history=include_history))
    return projection


# LLM: 提示只在本次确实写了描述时计算，资产目录每次调用只读一次；提示不阻断、不回滚已提交的写入。
# 函数用途: 生成 create/update 成功回执（含描述字段与非阻断 warnings）。
def _monitor_write_success(agent, repository, action: str, job: dict[str, object], description, *, warn: bool,
                           cleared: bool = False, credential_report=None) -> ToolHandlerOutcome:
    projection = _with_monitor_detail(repository, job, _job_projection(job, agent=agent), include_history=False)
    payload: dict[str, object] = {"job": projection, "settings_summary": _settings_summary(agent, job)}
    if cleared:
        payload["credential_targets_cleared"] = True
        payload["next_action"] = "脚本已更换或移除，已清除原凭据绑定。如需重新绑定，请用 schedule update 提交 job_id 和新的 credential_targets。"
    if warn:
        warnings = monitor_reference_warnings(agent, job, projection.get("description") or description or "")
        if warnings:
            payload["warnings"] = warnings
    if credential_report is not None and "credential_targets" in projection:
        payload["credential_targets"] = _credential_report(credential_report, job)
    return _success(action, payload)


def _label_job_targets(job):
    from ..assets.descriptor import execution_target_label

    for row in (job, *job['rules'], job.get('current_run')):
        if not isinstance(row, dict):
            continue
        target = row.get('execution_target')
        if isinstance(target, dict):
            row['execution_target'] = execution_target_label(target)
            if target.get('input_ref'):
                row['execution_target_input_ref'] = target['input_ref']


def _settings_summary(agent, job):
    from .monitor_attention import _effective_policy
    from .monitor_state import _view
    from .policy import normalize_policy

    notices = _effective_policy(job)
    same_cause = notices['same_cause_pause_after']
    descriptions = {}
    for rule in job.get('rules') or [None]:
        view = _view(job, rule) if rule else job
        policy = normalize_policy(view.get('policy'))
        retry = '自动重跑 1 次' if (policy['on_failure'] or {}).get('retry_once') else '不自动重跑'
        threshold = policy['failure_pause_after']
        pauses = [f'连续失败 {threshold} 次后暂停'] if threshold else []
        if same_cause:
            pauses.append(f'同一原因连续失败 {same_cause} 次后暂停')
        pause = '，'.join(pauses) or '连续失败不自动暂停'
        delivery = view.get('delivery') or {}
        mode = delivery.get('mode', 'origin')
        if mode in {'local', 'none'}:
            ordinary = '普通结果仅留档'
        elif mode == 'origin':
            ordinary = '有对外事项时发回原会话' if delivery.get('reply_policy') == 'explicit' else '普通结果发回原会话'
        else:
            ordinary = '普通结果按目标投递策略发送'
        descriptions.setdefault(f'确定失败时{retry}，{pause}，{ordinary}', []).append(rule['id'] if rule else '')
    summary = '。'.join((f'规则 {"、".join(ids)}：' if len(descriptions) > 1 else '') + text
                       for text, ids in descriptions.items())
    failure = '失败时提醒' if notices['notify_on_failure'] else '不发失败提醒'
    recovery = '恢复时提醒' if notices['notify_on_recovery'] else '不发恢复提醒'
    unknown = '结果未知时仍会问你' if notices['notify_on_uncertain'] else '结果未知时记入监控状态，其他待决定事项仍会问你'
    destinations = _notice_destination_text(agent, job.get('delivery') or {})
    extras = extras_text(job)
    return f'{summary}。{failure}，{recovery}。{unknown}。{destinations}。' + (f'{extras}。' if extras else '')


def _notice_destination_text(agent, delivery):
    from ..runtime_errors import DataCorruptionError

    specs = delivery.get('targets') or ()
    if not specs:
        return '提醒沿用监控会话的通知设置'
    directory = {}
    if any(spec['target_kind'] == 'channel_binding' for spec in specs):
        try:
            directory = {row['binding_id']: row for row in available_delivery_targets(agent)}
        except (OSError, ValueError, DataCorruptionError):
            # 写入已提交，目录短暂不可读时不能把成功回执改成写失败。
            pass
    labels = []
    for spec in specs:
        kind = spec['target_kind']
        if kind == 'channel_binding':
            try:
                row = verified_target_row(directory, spec)
            except ScheduleDeliveryTargetUnauthorized:
                label = '已设置的目标（当前无法核对）'
            else:
                label = '本地会话' if row['local'] else row['channel']
                if row['channel'] == 'feishu':
                    label = '飞书群聊' if agent.home_paths.owner_kind == 'group' else '飞书私聊'
        else:
            label = '原会话' if kind == 'origin' else '本地会话'
        labels.append(label)
    if delivery.get('include_origin'):
        labels.append('原会话')
    return '提醒发到' + '、'.join(dict.fromkeys(labels))


# LLM: 白名单投影原 job 与 active run；metadata_only 不读取 name/prompt/skill_refs，不暴露内部 CAS version。
# 函数用途: 展示监控定义代次、前置脚本、通知策略及只读旧规则提示。
def _job_projection(
    job: dict[str, object],
    *,
    agent,
    active_run: dict[str, object] | None = None,
    metadata_only: bool = False,
) -> dict[str, object]:
    from ..runtime_context import is_main_agent_run
    from .execution_policy import rounds_run_apart
    from .policy import normalize_policy

    rules = job.get("rules") or []
    # 单规则监控的运行状态只在该规则上结算，历史账本的顶层可能仍是建监控时的值。
    run_state = rules[0] if len(rules) == 1 else job
    def_gen = job.get("definition_generation")
    if def_gen is None:
        def_gen = monitor_logic_version(job)
    payload: dict[str, object] = {
        "job_id": job["job_id"],
        "execution_mode": "background" if (rounds_run_apart(agent) or normalize_execution(job.get("execution"))["mode"] == "isolated"
                                           or job.get("source_thread_id", job["thread_id"]) != job["thread_id"]) else "current",
        "status": job["status"],
        "alias": job.get("alias", job["job_id"]),
        "run_count": job.get("run_count"),
        "rules": ([{key: value for key, value in rule.items() if key in {"id", "use_llm", "enabled", "next_run_at", "last_run_at", "last_run_status", "run_count"} or not metadata_only} for rule in rules]),
        **({"rules_read_only": True, "rules_note": RULES_DEPRECATED_MESSAGE} if rules else {}),
        "schedule": ({key: value for key, value in job.get("schedule", {}).items()
                      if key in {"kind", "at", "timezone", "every_seconds", "anchor_at", "expression"}}
                     if metadata_only else job.get("schedule")),
        "next_run_at": iso_from_timestamp(job.get("next_run_at")),
        "misfire_grace_seconds": job["misfire_grace_seconds"],
        "definition_generation": def_gen,
        "last_run_at": iso_from_timestamp(job.get("last_run_at")),
        "last_run_status": run_state.get("last_run_status") or "",
        "last_error_code": run_state.get("last_error_code") or "",
        **({"last_error_message": reason} if (reason := origin_problem(job)) else {}),
        "policy": normalize_policy(job.get("policy")),
        **({"pending_rounds": job["pending_rounds"]} if job.get("pending_rounds") else {}),
        "notice_policy": notice_switch_settings(job),
        "execution": normalize_execution(job.get("execution")),
        "delivery": visible_delivery(job, normalize_delivery(job.get("delivery"))),
        "notification_binding_version": int((job.get('notification_binding') or {}).get('version') or 0),
        "pre_script_enabled": bool(str(job.get("pre_script") or "").strip()),
        **({"self_heal": dict(job["attention"]["self_heal"])} if (job.get("attention") or {}).get("self_heal") else {}),
        "consecutive_failures": run_state.get("consecutive_failures", 0),
        "failure_streak": _failure_streak_projection(run_state.get("failure_streak")),
        "backoff_until": iso_from_timestamp(run_state.get("backoff_until")),
        "current_run": _run_projection(active_run, metadata_only=metadata_only) if active_run is not None else None,
    }
    if metadata_only:
        payload["delivery"] = {key: value for key, value in payload["delivery"].items()
                               if key in {"mode", "reply_policy", "include_origin", "urgent", "urgent_on_failure"}}
        return payload
    if notice := extras_text(job):
        payload["notice_summary"] = notice
    payload["creator"] = job.get("creator")
    if job.get("paused_by"):
        payload["paused_by"] = job["paused_by"]
    payload["name"] = job["name"]
    payload["creator_display"] = job.get("creator_display") or "创建者身份待核验"
    pre_script = str(job.get("pre_script") or "").strip() or None
    payload["pre_script"] = pre_script
    payload["pre_script_inputs"] = deepcopy(job.get("pre_script_inputs") or {}) if pre_script else None
    # 监控详情是可编辑的最新配置，子执行只能从当轮冻结快照发现目标。
    if "credential_targets" in job and (not job["credential_targets"] or is_main_agent_run(agent, agent._current_run_params)):
        payload["credential_targets"] = list(job["credential_targets"])
    if job.get("execution_target") is not None:
        payload["execution_target"] = job.get("execution_target")
    payload["skill_refs"] = job.get("skill_refs") or []
    payload["prompt"] = str(job.get("prompt") or "")
    return payload


# LLM: 白名单读取 run 状态、时间及预检原工具原因码；不读取回复/错误正文，执行成功不推导交付成功。
# 函数用途: 展示执行、交付和预检错误来源；纯元数据模式排除自由文本。
def _failure_streak_projection(streak: object) -> dict[str, object] | None:
    """将任务连续失败状态裁剪为可暴露的结构化只读投影。"""
    if not isinstance(streak, dict):
        return None
    return {
        "started_run_id": str(streak.get("started_run_id") or ""),
        "first_failed_at": streak.get("first_failed_at"),
        "last_failed_at": streak.get("last_failed_at"),
        "count": int(streak.get("count") or 0),
        "investigation_run_id": str(streak.get("investigation_run_id") or ""),
        "investigation_status": str(streak.get("investigation_status") or ""),
        "retry_run_id": str(streak.get("retry_run_id") or ""),
    }


def _parse_statuses(value: object, *, action: str) -> tuple[str, ...]:
    allowed = {"active", "paused"} if action == "list" else frozenset(
        {"queued", "claimed", "running", "waiting", "done", "failed", "unknown", "cancelled", "skipped", "superseded"}
    )
    if value is None or value == "":
        return ()
    raw_items = [value] if isinstance(value, str) else list(value) if isinstance(value, (list, tuple)) else None
    if raw_items is None:
        raise ScheduleValidationError(f"{action}.status 必须是字符串或状态列表，仅支持 {sorted(allowed)}")
    cleaned: list[str] = []
    for item in raw_items:
        if not isinstance(item, str) or not item.strip():
            raise ScheduleValidationError(f"{action}.status 元素必须是非空字符串，仅支持 {sorted(allowed)}")
        normalized = item.strip()
        if normalized not in allowed:
            raise ScheduleValidationError(f"{action}.status 含不支持的状态 '{normalized}'，仅支持 {sorted(allowed)}")
        if normalized not in cleaned:
            cleaned.append(normalized)
    return tuple(cleaned)


def _pending_history(agent, repository, job_id, *, statuses, since, until, trigger, limit):
    """终态历史仍按结束时间分页。另列等待中的轮次，时间过滤用预约时间。"""
    from .control import pending_run_fields

    if statuses and not {"queued", "claimed", "running"}.intersection(statuses):
        return []
    store = repository._store_snapshot(readonly=True, include_clock=False)
    rows = repository._runs_for_jobs(store, {job_id})
    current = time.time()
    result = []
    for run in sorted(rows, key=lambda row: row["created_at"], reverse=True):
        if (statuses and run["status"] not in statuses) or (trigger and run.get("trigger") != trigger):
            continue
        reserved = run["created_at"]
        if (since is not None and reserved < since) or (until is not None and reserved > until):
            continue
        if fields := pending_run_fields(agent, run, current):
            result.append({"run_id": run["run_id"], "rule_id": run.get("rule_id") or "rule1",
                           "trigger": run.get("trigger", ""), "status": run["status"],
                           "definition_generation": run["definition_generation"],
                           "reserved_at": iso_from_timestamp(reserved),
                           "started_at": iso_from_timestamp(run.get("started_at")), **fields})
            if len(result) == limit:
                break
    return result


def _parse_history_time_bound(value: object, *, field_name: str) -> float | None:
    """解析 schedule(action='history') 的 since/until 时间边界为 Unix 秒数。"""
    if value is None or value == "":
        return None
    try:
        return float(parse_instant(value).timestamp())
    except (ScheduleValidationError, ValueError, TypeError) as exc:
        raise ScheduleValidationError(
            f"history.{field_name} 时间格式无效（请传 ISO-8601 字符串，如 2026-11-18T00:00:00Z）: {exc}"
        ) from exc


def _run_target_exit_code(run: dict[str, object]) -> int | None:
    """从 target_outcome 或执行目标 JSON 响应中提取整数 exit_code（无则返回 None）。"""
    target_outcome = run.get("target_outcome")
    if isinstance(target_outcome, dict):
        code = target_outcome.get("exit_code")
        if type(code) is int:
            return code
        raw_resp = target_outcome.get("response")
        if isinstance(raw_resp, str) and raw_resp.strip().startswith("{"):
            try:
                parsed = json.loads(raw_resp)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and type(parsed.get("exit_code")) is int:
                return int(parsed["exit_code"])
    if run.get("execution_target") is not None:
        raw_run_resp = run.get("response")
        if isinstance(raw_run_resp, str) and raw_run_resp.strip().startswith("{"):
            try:
                parsed = json.loads(raw_run_resp)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and type(parsed.get("exit_code")) is int:
                return int(parsed["exit_code"])
    return None


def _run_projection(run: dict[str, object], *, metadata_only: bool = False) -> dict[str, object]:
    postcheck_obs = (
        run.get("postcheck_observation")
        if isinstance(run.get("postcheck_observation"), dict)
        else {}
    )
    started_ts = run.get("started_at")
    ended_ts = run.get("ended_at")
    duration_seconds = (
        round(max(0.0, float(ended_ts) - float(started_ts)), 3)
        if started_ts and ended_ts
        else None
    )
    target_exit_code = _run_target_exit_code(run)
    payload = {
        "execution": normalize_execution(run.get("execution"), allow_legacy_cwd=True),
        "origin_thread_id": run.get("origin_thread_id", run.get("thread_id")),
        "thread_id": run.get("thread_id"),
        "precheck_status": (run.get("precheck_observation") or {}).get("status", "pending" if run.get("precheck") else "disabled"),
        "precheck_observation": {key: value for key, value in (run.get("precheck_observation") or {}).items()
                                 if key in {"status", "call_id", "observed_at", "error_code", "error_type", "tool_error_code"}},
        "postcheck_status": postcheck_obs.get("status", "pending" if run.get("postcheck") else "disabled"),
        "failure_kind": str(run.get("failure_kind") or postcheck_obs.get("failure_kind") or ""),
        "duration_seconds": duration_seconds,
        "target_exit_code": target_exit_code,
        "rule_id": run.get("rule_id", "rule1"),
        "use_llm": run.get("use_llm", True),
        "run_id": run["run_id"],
        "job_id": run["job_id"],
        "trigger": run.get("trigger") or "",
        "status": run["status"],
        "scheduled_for": iso_from_timestamp(run.get("scheduled_for")),
        "reserved_at": iso_from_timestamp(run.get("created_at")),
        "queue_deadline_at": iso_from_timestamp(run.get("queue_deadline_at")),
        **({"run_deadline_at": iso_from_timestamp(run["run_deadline_at"])} if run.get("run_deadline_at") else {}),
        **({"pending_rounds": run["pending_rounds"]} if run.get("pending_rounds") else {}),
        "misfire_policy": run.get("misfire_policy", "skip"),
        "lateness_seconds": run.get("lateness_seconds"),
        "claimed_at": iso_from_timestamp(run.get("claimed_at")),
        "started_at": iso_from_timestamp(run.get("started_at")),
        "waiting_since": iso_from_timestamp(run.get("waiting_since")),
        "updated_at": iso_from_timestamp(run.get("updated_at")),
        "ended_at": iso_from_timestamp(run.get("ended_at")),
        "delivery_status": run.get("delivery_status") or "",
        # 本地会话里的答复已写进原会话（TUI 打开时可见），not_applicable 只表示没有另外外发，不是没送到。
        "delivered_to_conversation": run.get("transcript_delivered") is True,
        "error_code": run.get("error_code") or "",
    }
    pre_script = run.get("pre_script_observation")
    if isinstance(pre_script, dict):
        observation = {key: pre_script[key] for key in ("status", "started", "exit_code", "error_code")
                       if key in pre_script}
        if not metadata_only and pre_script.get("error_message"):
            observation["error_message"] = pre_script["error_message"]
        payload["pre_script_observation"] = observation
    if not metadata_only:
        payload.update({
            'execution_target': run.get('execution_target'),
            # 目标开跑时记下的才是这一轮实际用的定义；建监控时的引用只在还没开跑时兜底。
            'execution_definition_ref': (run.get('target_start') or {}).get('definition') or run.get('execution_definition_ref'),
            'definition_generation': run.get('definition_generation'),
            'model_call_count': run.get('model_call_count'),
            "postcheck_checks": list(postcheck_obs.get("checks") or [])[:8],
            "delivery_reason": run.get("delivery_reason") or "",
            "error_message": run.get("error_message") or "",
            "response_preview": str(run.get("response") or "")[:500],
        })
        if reached := outcome_text(run.get("notice_outcomes")):
            payload["notice_outcome"] = reached
    return payload


def _prepare_credential_targets(agent, targets, *, pin_cards):
    """卡片只能在创建或显式改绑时选择，不能把晚到的卡片当成原授权。"""
    from ..assets.asset_dependents import unattended_run
    from ..conversation.tool_approval_scope import tool_approval_scope
    from ..runtime_context import is_main_agent_run
    from ..user_space.task_credential_groups import (
        select_space_credential,
        space_credential_error,
        subagent_credential_scope,
    )
    from ..user_space.task_credential_storage import CredentialInputError

    current = agent._current_run_params if targets else None
    if pin_cards and targets and unattended_run(current):
        raise MonitorAssetInputError("CREDENTIAL_NOT_AUTHORIZED", "后台轮次不能绑定凭据，监控未修改。请由本人在原会话确认绑定。")
    report, bindings = {}, {}
    scope = grant = None
    if targets and not is_main_agent_run(agent, current):
        scope = tool_approval_scope(agent, current.run_id)
        grant = subagent_credential_scope(agent, scope)
    for target in targets:
        try:
            selection = select_space_credential(agent, target, notify_expiry=False, scope=scope, task_scope=grant)
        except CredentialInputError as exc:
            report[target] = {"target": target, "status": "unavailable", "message": str(exc)}
            continue
        except (LookupError, OSError, RuntimeError, ValueError) as exc:
            report[target] = {"target": target, "status": "unavailable",
                              "message": f"当前无法核验空间凭据（{type(exc).__name__}），请稍后重新绑定。"}
            continue
        if selection.status == "not_granted":
            raise MonitorAssetInputError(
                "CREDENTIAL_NOT_AUTHORIZED", f"当前子任务未获授权使用 {target}，监控未修改。请原发起人在原聊天中确认绑定。",
            )
        item = {"target": target, "status": selection.status, "credential_ref": selection.credential_ref,
                "selection_reason": selection.reason}
        if selection.status != "selected":
            error = space_credential_error(selection)
            item.update(message=str(error), card_guidance=error.diagnostic.get("card_guidance", ""))
            if pin_cards:
                item["message"] += " 卡片就绪后，请由本人重新绑定监控。"
        elif pin_cards:
            bindings[target] = {"credential_ref": selection.credential_ref, "generation": selection.row.get("generation", 1)}
        report[target] = item
    return bindings, report


def _credential_report(prepared, job):
    report = []
    for target in job.get("credential_targets", []):
        pin = (job.get("credential_bindings") or {}).get(target)
        item = prepared.get(target, {})
        if not job.get("pre_script"):
            item = item or {"target": target, "status": "declared"}
        elif pin and item.get("credential_ref") != pin["credential_ref"]:
            item = {"target": target, "status": "bound", "credential_ref": pin["credential_ref"]}
        elif not pin and (not item or item.get("status") == "selected"):
            item = {"target": target, "status": "unbound", "message": "原监控未绑定卡片，请由本人重新绑定。"}
        report.append(item)
    return report


def _success(action: str, payload: dict[str, object]) -> ToolHandlerOutcome:
    return ToolHandlerOutcome(
        "schedule",
        True,
        json.dumps({"ok": True, "action": action, **payload}, ensure_ascii=False,
                   separators=(",", ":") if action == "list" else None),
        result_envelope={key: payload[key] for key in ("settings_summary", "credential_targets") if key in payload},
    )


# LLM: 仅消费本工具_success的结构化JSON.job，不读模型正文；调用方已退出policy锁，仅替换output，原权限/效果及其它回执不变。
# 函数用途: 给成功创建或修改回执补同一创建者展示；可选有界姓名刷新失败沿原未知姓名，不改原job或成功状态。
def _with_creator_display(agent, outcome):
    if not outcome.ok:
        return outcome
    payload = json.loads(outcome.output)
    if not isinstance(payload.get('job'), dict):
        return outcome
    from .creator_access import creator_display_rows

    payload['job'] = creator_display_rows(agent, [payload['job']])[0]
    return replace(outcome, output=json.dumps(payload, ensure_ascii=False))


# LLM: 元数据错误只输出固定错误码；已知写前拒绝保持 not_started，写入异常才允许 unknown。
# 函数用途: 生成结构化失败；元数据查询不回显含正文或私有路径的异常说明。
def _error(
    message: str,
    code: str,
    *,
    effect_outcome: str = "not_started",
    metadata_only: bool = False,
    exception_type: str = "",
    next_action: str = "",
) -> ToolHandlerOutcome:
    if metadata_only:
        safe_err = f"scheduler 只读查询未成功（{exception_type or code}）"
        body: dict[str, object] = {
            "ok": False,
            "error": safe_err,
            "error_code": code,
            "effect_outcome": effect_outcome or "not_started",
            "metadata_only": True,
        }
        if exception_type:
            body["exception_type"] = exception_type
        if next_action:
            body["next_action"] = next_action
    else:
        body = {"ok": False, "error": message}
        if next_action:
            body["next_action"] = next_action
    return ToolHandlerOutcome(
        "schedule",
        False,
        json.dumps(body, ensure_ascii=False),
        error_code=code,
        effect_outcome=effect_outcome,
        next_action=next_action,
    )


__all__ = ["ScheduleTool", "build_schedule_tool_model_spec"]


# LLM: 创建与查询共用宿主专有 actor/不可变来源；模型 attrs 与群最新发言者不提供身份，冲突不降级。
# 函数用途: 取得准确监控创建人，本机任务保留 local 标记，未知 IM 来源明确拒绝。
def _creator_identity(agent, thread_id):
    actor = resolve_host_actor(agent, thread_id)
    return {'channel': actor.channel, 'actor_id': actor.actor_id} if actor else {'local': True}


# LLM: 查询只使用已经装配的当前owner仓库，全群创建者可见；写授权在authorize_job统一核对，显示名不授予权限。
# 函数用途: 给当前空间的监控添加可信创建者展示，与slash同空间，不跨群合并。
def _visible_jobs(agent, jobs):
    from .creator_access import creator_display_rows
    if getattr(getattr(agent, 'home_paths', None), 'owner_kind', '') == 'group':
        thread_id, _task = _conversation_scope(agent)
        _creator_identity(agent, thread_id)
    return creator_display_rows(agent, jobs)
