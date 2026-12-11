# LLM: 持久计划经原owner/typed actor提交；成功回执的姓名沿原展示投影且在policy锁外补充，名字/回复不授权。
# 模块用途: 统一登记管理计划及多通道通知；投递引用只认当前owner认证目录，展示资料不改变权限。
from __future__ import annotations

import json
import time
from contextlib import nullcontext
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import replace
from typing import TYPE_CHECKING

from ..assets.asset_description import AssetDescriptionError, apply_description, description_view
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
from .delivery_policy import (
    DELIVERY_SCHEMA,
    ScheduleDeliveryTargetUnauthorized,
    available_delivery_targets,
    creation_delivery,
    delivery_from_params,
    normalize_delivery,
    validate_delivery_targets,
    verified_target_row,
)
from .event_source_tool import (
    EVENT_SOURCE_INPUT_SCHEMA,
    EventSourceInputError,
    prepare_event_sources,
    schedule_from_event_input,
)
from .execution_policy import (
    EXECUTION_SCHEMA,
    EXECUTION_TARGET_SCHEMA,
    PRECHECK_SCHEMA,
    capture_business_context,
    normalize_execution,
    normalize_precheck,
    resolve_execution_target,
    validate_execution_for_agent,
)
from .monitor_attention import NoticePolicyError, notice_switch_patch, notice_switch_settings
from .monitor_state import (
    USES_KINDS,
    MonitorAssetChange,
    MonitorAssetInputError,
    RecentMonitorGuard,
    declared_rule_uses,
    monitor_create_precheck,
    monitor_description_from_definition,
    monitor_detail_fields,
    monitor_list_fields,
    monitor_logic_version,
    monitor_reference_warnings,
    normalize_creation_basis,
    normalize_uses,
    prior_monitor_snapshots,
    read_description_block,
    read_description_blocks,
    recent_monitor_rows,
    same_definition_value,
    set_monitor_description,
)
from .policy import normalize_policy
from .postcheck import POSTCHECK_SCHEMA, normalize_postcheck
from .repository import (
    SchedulerConflictError,
    SchedulerJobCreateRequest,
    SchedulerNotFoundError,
    SchedulerRecentMonitorExists,
    SchedulerRepositoryError,
    SchedulerStateError,
)
from .rules import RULES_SCHEMA
from .schedule import ScheduleValidationError, build_schedule, iso_from_timestamp, parse_instant

if TYPE_CHECKING:
    from ..core import SimpleAgent

_ACTIONS = ("create", "list", "search", "get", "update", "revert", "update_delivery", "delivery_targets", "pause", "resume", "delete", "takeover", "execution", "cancel", "recover", "run_now", "history", "status",
            "shadow_start", "shadow_status", "shadow_stop", "shadow_rollback")
_SHADOW_ACTIONS = frozenset({"shadow_start", "shadow_status", "shadow_stop", "shadow_rollback"})


def _annotate_props(node: object, descriptions: dict[str, str]) -> None:
    if not isinstance(node, dict):
        return
    props = node.get("properties")
    if not isinstance(props, dict):
        return
    for key, text in descriptions.items():
        child = props.get(key)
        if isinstance(child, dict) and not child.get("description"):
            child["description"] = text


def _annotate_execution_target_schema(node: dict[str, object]) -> dict[str, object]:
    node.setdefault("description", "可选绑定固化脚本或工作流资产作为计划到期时的确定性执行目标。")
    _annotate_props(
        node,
        {
            "kind": "绑定执行目标资产类型（如 script 或 workflow）。",
            "asset_id": "绑定执行的脚本或工作流稳定资产 ID。",
            "execution_definition_ref": "定义引用由宿主保存时生成，调用时省略。",
            "input_ref": "传给目标资产运行时的结构化输入包装对象。",
        },
    )
    props = node.get("properties")
    if isinstance(props, dict):
        input_ref = props.get("input_ref")
        _annotate_props(input_ref, {"inputs": "传给目标脚本或工作流运行时的 JSON 入参字典。"})
    return node


# LLM: 只声明 {kind,id} 形状和上限；资产是否存在由工具写后给出提示，不在 schema 里校验。
# 函数用途: 生成顶层与规则级 uses 共用的输入 schema。
def _uses_schema(description: str) -> dict[str, object]:
    return {"type": "array", "maxItems": 32, "description": description,
            "items": {"type": "object", "additionalProperties": False, "required": ["kind", "id"],
                      # 模型常写错的键：被拒时直接说该怎么写（每项只有 kind 和 id）。
                      MISPLACED_FIELD_HINTS_KEY: {
                          **dict.fromkeys(("type", "asset_type"), '改写成 "kind"（workflow、script 或 skill），例: {"kind":"workflow","id":"<ID>"}'),
                          **dict.fromkeys(("workflow_id", "script_id", "skill_id", "asset_id", "ref", "name"),
                                          '改写成 "id"，例: {"kind":"workflow","id":"<ID>"}'),
                          "version": "uses 只声明资产身份，不带版本。写 kind 和 id。",
                      },
                      "properties": {
                "kind": {"type": "string", "enum": list(USES_KINDS), "description": "被引用资产类型：workflow、script 或 skill。"},
                "id": {"type": "string", "description": "被引用资产的稳定资产 ID（list 或资产查看命令给出的 ID）。"}}}}


def _annotate_delivery_schema(node: dict[str, object], *, policy_alias: bool = False) -> dict[str, object]:
    node["description"] = (
        "通知投递策略兼容入参对象（语义同 delivery，二者同时提供时不可冲突）。"
        if policy_alias
        else "计划运行结果的通知投递策略对象（如 mode=origin/local/none、触发门槛及认证多通道目标）。"
    )
    _annotate_props(
        node,
        {
            "mode": "普通结果的投递模式：origin 发回原创建会话，local 或 none 仅留档；待决定事项仍会通知。",
            "follow_latest_channel_session": "是否自动跟随同一通道绑定的最新活跃会话投递。",
            "include_origin": "显式指定 targets 时是否同时保留原创建会话通知。",
            "targets": "引用 delivery_targets 已验证的收件目标。监控级失败、恢复与待决定提醒发到这些目标。",
        },
    )
    props = node.get("properties")
    if isinstance(props, dict) and isinstance(props.get("targets"), dict):
        _annotate_props(
            props["targets"].get("items"),
            {
                "binding_id": "delivery_targets 返回的已认证目标绑定唯一 ID。",
                "channel": "通知目标通道标识（如 feishu、telegram、local）。",
                "account_id": "宿主已认证通道账号 ID。",
                "chat_id": "已认证目标私聊或群会话精确 chat_id。",
                "target_kind": "目标类型：channel_binding 取已验证的绑定，origin 取原会话，local 取本地记录。",
                "min_severity": "向该目标外发通知的最低严重级别。",
                "severities": "允许投递到该目标的精确严重级别数组。",
            },
        )
    return node


def _build_annotated_schedule_subschemas() -> dict[str, dict[str, object]]:
    event_source = deepcopy(EVENT_SOURCE_INPUT_SCHEMA)
    event_source.setdefault("description", "schedule_kind=event_source 时必填的已授权群成员或机器人消息订阅配置。")
    _annotate_props(
        event_source,
        {
            "max_batch_events": "单次触发最多合并消费的事件条数。",
            "min_interval_seconds": "相邻两次事件触发之间的最小间隔秒数。",
        },
    )

    execution = deepcopy(EXECUTION_SCHEMA)
    _annotate_props(
        execution,
        {
            "mode": "计划触发时的会话上下文执行模式（如独立后台会话或沿用原会话）。",
            "model_policy": "触发执行时的模型选用策略（跟随默认或固定指定 profile）。",
            "profile_id": "固定模型策略下选用的当前可用模型 profile_id。",
        },
    )

    execution_target = _annotate_execution_target_schema(deepcopy(EXECUTION_TARGET_SCHEMA))
    delivery = _annotate_delivery_schema(deepcopy(DELIVERY_SCHEMA), policy_alias=False)
    delivery_policy = _annotate_delivery_schema(deepcopy(DELIVERY_SCHEMA), policy_alias=True)

    rules = deepcopy(RULES_SCHEMA)
    rule_item = rules.get("items") if isinstance(rules, dict) else None
    if isinstance(rule_item, dict):
        _annotate_props(
            rule_item,
            {
                "id": "多规则监控任务中单条规则的稳定唯一编号。",
                "name": "单条监控规则的简短名称。",
                "enabled": "该条规则是否启用（默认 true）。",
                "depends_on": "当前规则前置依赖的同任务规则编号列表。",
                "schedule": "该条规则独立的定时触发或 event_source 订阅配置对象。",
                "precheck": "唤醒分析前先执行的轻量工具预检配置对象。",
                "tool": "不经过 LLM、直接执行的确定性工具调用配置对象。",
                "condition": "基于前序规则或预检输出字段判断的结构化条件对象。",
                "use_llm": "满足前置条件后是否调用 LLM 生成判断与通知。",
                "prompt": "该条规则专用的 LLM 执行提示词。",
                "execution": "该条规则局部覆盖的执行上下文与模型策略对象。",
                "policy": "该条规则局部覆盖的逾期与失败退避策略对象。",
                "delivery": "该条规则局部覆盖的通知投递策略对象。",
            },
        )
        rprops = rule_item.get("properties")
        if isinstance(rprops, dict):
            rprops["uses"] = _uses_schema("该条规则声明会用到的工作流、固定脚本或 skill（结构化 ID，算逻辑字段）。")
            _annotate_props(
                rprops.get("condition"),
                {
                    "rule_id": "作为比较数据来源的前序规则 ID。",
                    "pointer": "提取比较值的 JSON 字段路径或指针。",
                    "op": "结构化比较操作符，只支持 eq、ne、exists、truthy；要比大小时先让脚本输出布尔字段再用 truthy。",
                    "value": "参与比较的目标阈值或期望常量。",
                    "max_age_seconds": "允许复用前序规则结果的最大有效秒数。",
                },
            )
            if isinstance(rprops.get("delivery"), dict):
                _annotate_delivery_schema(rprops["delivery"], policy_alias=False)
            if isinstance(rprops.get("execution"), dict):
                _annotate_props(
                    rprops["execution"],
                    {
                        "mode": "该规则局部覆盖的执行上下文模式。",
                        "model_policy": "该规则局部覆盖的模型选择策略。",
                        "profile_id": "该规则局部指定的模型 profile_id。",
                    },
                )
            if isinstance(rprops.get("policy"), dict):
                _annotate_props(rprops["policy"], {"misfire": "逾期策略：skip 跳过或 coalesce 合并补跑一次。"})
            if isinstance(rprops.get("execution_target"), dict):
                _annotate_execution_target_schema(rprops["execution_target"])
            if isinstance(rprops.get("schedule"), dict):
                _annotate_props(
                    rprops["schedule"],
                    {
                        "kind": "单条规则的计划触发类型（at、every、cron 或 event_source）。",
                        "at": "kind=at 时的未来绝对 ISO-8601 时间。",
                        "every_seconds": "kind=every 时的固定间隔秒数。",
                        "anchor_at": "kind=every 时的可选周期对齐锚点时间。",
                        "expression": "kind=cron 时的五段 cron 表达式。",
                        "timezone": "解析规则时间使用的 IANA 时区。",
                        "max_batch_events": "kind=event_source 时单次最大事件批大小。",
                        "min_interval_seconds": "kind=event_source 时最小触发间隔秒数。",
                    },
                )
                for branch in rprops["schedule"].get("oneOf", ()):
                    _annotate_props(branch, {"kind": "单条规则的计划触发类型判别字段。"})
            if isinstance(rprops.get("tool"), dict):
                _annotate_props(
                    rprops["tool"],
                    {
                        "name": "该规则直接调用的受权工具名称。",
                        "arguments": "传给该规则工具的 JSON 参数字典。",
                    },
                )
    return {
        "event_source": event_source,
        "execution": execution,
        "execution_target": execution_target,
        "delivery": delivery,
        "delivery_policy": delivery_policy,
        "rules": rules,
    }


# LLM: 公开单计划与每条规则只选择消息引用，原宿主解析canonical来源；发现元数据不路由/授权，完成只认repository回执。
# 函数用途: 声明计划、认证投递目录与更新参数；新目标必须引用delivery_targets，不接受隐藏身份或任意地址。
# LLM: 影子动作参数全部带说明（工具 schema 覆盖测试要求）；校验细节在 shadow_policy，schema 只给形状。
# 函数用途: 返回 shadow_start 等影子动作的参数 schema。
def _shadow_schema_properties() -> dict[str, object]:
    path_list = {"type": "array", "maxItems": 8, "items": {"type": "string"},
                 "description": "生产里这个脚本被调用时的路径（相对工作区或绝对路径，按后缀匹配），如 monitor/judge.py。"}
    return {
        "candidate": {"type": "object", "description": "shadow_start 可选：候选执行目标，只能是已 publish 的工作流版本；省略时用该监控自动生成的工作流（只有草稿时先自动发布）。",
            "properties": {
                "kind": {"type": "string", "enum": ["workflow"], "description": "只支持 workflow；提示词候选会被拒绝。"},
                "id": {"type": "string", "description": "工作流 ID。"},
                "version": {"type": "integer", "minimum": 1, "description": "workflows publish 返回的整数版本号。"},
                "inputs": {"type": "object", "description": "每轮影子与切换后正式运行传给工作流的固定输入。"},
            },
            "required": ["kind", "id", "version"], "additionalProperties": False},
        "description_after_switch": {"type": "string", "maxLength": 4000,
            "description": "shadow_start 可选：影子达标自动切换时写入的监控完整描述（R2，agent 维护，不需要用户确认）；省略时按切换后的执行目标自动生成。"},
        "parity": {"type": "object", "description": "shadow_start 可选：每轮比对哪些效果调用和事实，100% 一致才计入连续一致轮数；省略时把候选工作流里每个脚本步骤都当效果脚本比较调用次数和参数。",
            "properties": {
                "effect_scripts": {"type": "array", "maxItems": 32,
                    "description": "有外部效果的脚本（如写回、推送、记日志）；比较生产与影子各自的调用次数与规范化参数。",
                    "items": {"type": "object", "description": "一个效果脚本。", "properties": {
                        "label": {"type": "string", "description": "展示用短名，缺省用 script_id。"},
                        "script_id": {"type": "string", "description": "工作流步骤引用的固定脚本 ID（影子侧身份）。"},
                        "production_paths": path_list,
                        "compare_args": {"type": "boolean", "description": "是否比较规范化参数，默认 true；false 只比较次数。"},
                    }, "required": ["script_id"], "additionalProperties": False}},
                "facts": {"type": "array", "maxItems": 32,
                    "description": "可选的声明事实：生产侧取脚本退出码/次数/参数或对生产输出做正则，影子侧按键路径取步骤输出。",
                    "items": {"type": "object", "description": "一条事实。", "properties": {
                        "name": {"type": "string", "description": "事实名（字母数字._-）。"},
                        "production": {"type": "object", "description": "生产侧取值。", "properties": {
                            "script": {"type": "string", "description": "效果脚本 label、固定脚本 ID 或生产路径。"},
                            "field": {"type": "string", "enum": ["exit_code", "count", "args", "stdout_regex"],
                                      "description": "取退出码、调用次数、规范化参数，或对输出正文做一次正则 search。"},
                            "regex": {"type": "string", "description": "field=stdout_regex 时的正则（最多 200 字）。"},
                            "group": {"type": "integer", "minimum": 0, "description": "取第几个分组，0 是整个匹配。"},
                            "occurrence": {"type": "string", "enum": ["first", "last"], "description": "取第一次还是最后一次调用。"},
                        }, "required": ["script"], "additionalProperties": False},
                        "shadow": {"type": "object", "description": "影子侧取值。", "properties": {
                            "step_id": {"type": "string", "description": "候选工作流的步骤 ID。"},
                            "path": {"type": "string", "description": "步骤输出的键路径（a.b.0，末段 $len 取长度），或 $exit_code/$status。"},
                        }, "required": ["step_id"], "additionalProperties": False},
                    }, "required": ["name", "production", "shadow"], "additionalProperties": False}},
            },
            "additionalProperties": False},
        "step_policies": {"type": "object",
            "description": "shadow_start 可选：按 step_id 指定脚本步骤在影子里的处理；整个省略时脚本步骤一律 replay（找不到本轮生产同一调用就 block）；给了时未列出的非纯步骤一律 block（记录意图、给中性结果）。",
            "additionalProperties": {"type": "object", "description": "一个步骤的策略。", "properties": {
                "policy": {"type": "string", "enum": ["replay", "run", "block"],
                           "description": "replay 复用本轮生产同一脚本同一参数调用的结果；run 在只能写临时目录的沙箱里真实运行（必须 read_only=true）；block 不执行。"},
                "fallback": {"type": "string", "enum": ["block", "run"], "description": "replay 找不到同一调用时的退路，默认 block。"},
                "read_only": {"type": "boolean", "description": "声明该步骤只读、无外部副作用；run 必须为 true。"},
                "production_paths": path_list,
                "accept_exit_codes": {"type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 255},
                    "minItems": 1, "maxItems": 8,
                    "description": "仅 replay：哪些生产退出码算本步成功（如包装脚本把 run_round.sh 的 10 转成 0 时给 [0, 10]），默认 [0]。"},
            }, "required": ["policy"], "additionalProperties": False}},
        "switch_policy": {"type": "object", "description": "shadow_start 可选：覆盖本监控的自动切换门槛（缺省用设置参数，一致率固定 100%）。",
            "properties": {
                "min_rounds": {"type": "integer", "minimum": 1, "maximum": 10000, "description": "连续一致的生产轮次数。"},
                "min_hours": {"type": "number", "minimum": 0, "maximum": 720, "description": "连续一致至少跨越的小时数。"},
            },
            "additionalProperties": False},
    }


def build_schedule_tool_model_spec() -> ToolModelSpec:
    subschemas = _build_annotated_schedule_subschemas()
    file_event_limit = "没有本地文件变化事件源"
    return ToolModelSpec(
        name="schedule",
        description=(
            "管理当前用户自己的持久定时任务或提醒。IM 创建的任务在独立后台会话执行，默认只记录内部结果，TUI 创建沿原会话执行，"
            "网关重启后仍会恢复；支持一次、固定间隔、五段 cron 和已授权的飞书群成员或机器人消息订阅。"
            f"当前{file_event_limit}。用户要求事件触发时，说明这一限制；用户同意定时轮询后再创建检查任务。"
            "群内新建、扩展、恢复或手动运行须先由群主/真实邀请人通过 /group 显式授权；停止取消仍走原创建者权限。"
            "订阅指定群成员或机器人时用 schedule_kind=event_source 与 event_source.source_message_refs 原样指定本请求的引用；"
            "多规则在每条 rules[].schedule 填 kind=event_source 和同样的 source_message_refs，勿填写应用或租户身份。"
            "宿主核验来源，机器人正文只是外部资料。自然语言条件写 prompt；暂停或删除即可取消订阅。"
            "create 只登记未来计划，不会立即运行正文；run_now 才是立即触发，用户没要求就不要 run_now 试跑（在原会话执行的监控要等本轮结束才开跑，别在本轮里等）。用户要求建好定时计划但不现在执行时，"
            "应创建计划，不需要再索要一次确认，也不能只用 task_progress 保存计划草稿冒充定时计划。"
            "可显式设置独立上下文、固定模型、重叠与失败策略；需要变化检查时在 precheck 对象填写 tool_name 和 arguments。"
            "用户要求提醒、告警或定时报表且未指定收件人时，设置 delivery.mode=origin；纯巡检设置 local。"
            "「失败了飞书通知」：从 delivery_targets 选本人已验证的飞书私聊，填入 delivery.targets（mode=bound），失败、恢复和待决定事项都跟随该目标。"
            "「失败了自己重跑」用 policy.on_failure.retry_once=true；「不用通知」用 delivery.mode=local 或 none 留存普通结果，"
            "并设 notice_policy.notify_on_failure=false；如恢复也无需提醒，再关闭 notify_on_recovery。结果未知等需要本人决定的事项仍会通知。"
            "「连续失败 N 次就停」用 policy.failure_pause_after=N。创建或更新后，用回执的 settings_summary 向用户复述实际设置。"
            "只有出现事项才通知时，使用 delivery={mode:origin,reply_policy:explicit}，运行内按结构化通知意图决定外发。"
            "一次需求就是一个监控：同一需求有多个时间要求时做成同一监控的多条 rules；用户说“在 JOBnn 上加 X”就 update 那个监控并同步更新 description；"
            "只有用户明确要求另建一个时才新建。create 必须带 description（给人看的完整逻辑说明）；update 改动 prompt、rules、时间、执行目标、"
            "前后置检查、失败策略、skill 或 uses 时必须同时给出修改后的完整 description，否则返回 ASSET_DESCRIPTION_STALE；描述由 agent 自己维护，不需要用户确认。"
            "用户想让监控回到上一次修改前的样子时（说法不限，如「改回去」「还是上一版吧」「回到之前的」），对该监控用 revert 和 job_id，恢复存好的上次修改前的逻辑和描述；revert 本身也是一次修改，再 revert 会撤销这次恢复，不会再往前退；用户要更早的样子，就按他说的用 update 改。"
            "同一会话近期已建过监控时 create 返回 SCHEDULER_RECENT_MONITOR_EXISTS 和候选，按回执改用 update 加规则，或带 new_monitor_basis 原样引用用户要求另建的话。"
            "监控里每轮都一样的部分（用户给的固定步骤、固定命令或脚本、检查顺序）先用 workflows 做成工作流并发布："
            "固定命令用 tool_call+run_command 在原目录跑，退出码当信号（如 10 表示有变化）时写 ok_exit_codes；"
            "命令里每次会变的值（IP、时间等）还不能代入 run_command 命令，这样的命令留在 prompt 里；"
            "监控 prompt 写明每轮先运行该工作流、再按结果判断（需要模型判断的部分留在 prompt），uses 声明这个工作流；以后改流程就改工作流。"
            "每轮要跑的脚本先用 scripts register 固化，prompt 里写 script_id 并用 uses 声明；不要把本轮临时目录里的文件路径写进 prompt，那里会被清理。"
            "监控总是用脚本和工作流的最新内容，不能固定版本；用户想让以后的修改不影响这个监控时，复制一份脚本或工作流给它专用。"
            "不要为了试验去改动或运行与本次请求无关的脚本、工作流或监控。"
            "影子运行（用户说把某监控改成工作流、先影子运行）：shadow_start 只传 job_id 即可，省略 candidate 时用该监控自动生成的工作流（草稿自动发布）；"
            "该监控还没有自动生成的工作流时先用 scripts/workflows 建好并 publish，再传 candidate{kind:workflow,id,version}；"
            "parity、step_policies、description_after_switch 都可省略（缺省逐个比较工作流脚本步骤的调用与参数、脚本步骤复用本轮生产同一调用、"
            "切换后描述自动生成）；需要更细时再给 parity（effect_scripts 与 facts）和 step_policies（只读取证脚本 run+read_only）。"
            "之后每轮生产结束后台自动跑一次无外部副作用的影子并逐轮比对，"
            "连续一致达到门槛（默认 72 轮且 24 小时）自动切换执行目标和描述并通知用户，有差异继续影子并列出差异；"
            "用户问进度用 shadow_status，要停用 shadow_stop，要撤回切换用 shadow_rollback；全程不需要用户确认。"
            "allow_self_repair（允许自修，默认关）只能由用户本人决定，「失败了自己重跑」是 retry_once，不是自修：用户要求开/关时再设，不用引用用户原话；"
            "改、暂停、恢复、删除监控都不用传版本号，宿主按当前内容改；"
            "用户要的频率比每 60 秒一次还快（如每秒、一变化就告诉我）时，告诉他最快 60 秒一轮并按 60 秒建，不要为此另起常驻后台进程。"
            "用户说「停掉」「先别盯了」「暂停」用 pause；只有用户明确说删掉才 delete。"
            "用户说「那个监控」时先 search 找候选（query 写一句话，中文即可）：只有一个就用它，多个就问用户选哪个，没有就问要不要新建；不要用 list 翻全部。"
            "监控轮次、后台任务这类无人值守轮次只做这一轮该做的事：不要执行会话里以前的请求，也不要暂停或删除监控、改绑执行目标、给用户的监控加探针规则；确需调整时在本轮结果里告诉用户。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "action": {
                "type": "string",
                "enum": list(_ACTIONS),
                    "description": "create/list/get/update/revert/pause/resume/delete/takeover/execution/cancel/recover/run_now/history/status，"
                                   "delivery_targets 列出可投递的已认证目标，update_delivery 只改通知设置，"
                                   "以及影子运行 shadow_start/shadow_status/shadow_stop/shadow_rollback。takeover 只接管本机计划未来通知到当前绑定管理员私聊，不迁移执行。",
                },
                "job_id": {"type": "string", "description": "除 create/list/search/status 外，使用 search/list/get 返回的精确 job_id。"},
                "query": {"type": "string", "minLength": 1, "maxLength": 200,
                    "description": "search 必填：一句话写要找的监控（中文即可，如「每天晚上11点」「CPU」），按名称和描述排序。"},
                "name": {"type": "string", "description": "create 必填的简短名称；update 可选。"},
                "description": {"type": "string", "maxLength": 4000,
                    "description": "监控的完整描述（给人看的逻辑说明：做什么、何时、怎么判断、通知谁，最多 4000 字）。create 必填；"
                                   "update 改动逻辑时必填（R2），只改描述也可单独提交；改名称或通知不需要。"},
                "uses": _uses_schema("监控级（单任务即主提示词）声明会用到的工作流、固定脚本或 skill；不提供保持原值，传空数组清空。"),
                "new_monitor_basis": {"type": "string", "maxLength": 500,
                    "description": "仅在 create 返回 SCHEDULER_RECENT_MONITOR_EXISTS 且用户明确要求另建一个监控时填写：原样引用用户要求另建的原话（1～500 字）。"},
                "allow_self_repair": {"type": "boolean",
                    "description": ("允许自修开关（默认关）：开着时，这个监控用到的固定脚本/工作流出错后 agent 可以自己改逻辑并发布；关着时只能"
                                    "把诊断和修改方案告诉用户、等用户同意。只能由用户本人决定：用户在会话里要求开或关时才设，"
                                    "监控轮次、后台任务这类无人值守轮次里不能改。")},
                "prompt": {"type": "string", "description": "到点后执行的完整用户要求，执行与通知身份由宿主固定。"},
                "credential_targets": {"type": "array", "maxItems": 16, "items": {"type": "string", "minLength": 1},
                    "description": "可选：本监控依赖的系统URL或别名；每次运行从本空间凭据池解析，换卡/轮换无需改任务。"},
                "schedule_kind": {"type": "string", "enum": ["at", "every", "cron", "event_source"], "description": "计划类型。"},
                "event_source": subschemas["event_source"],
                "at": {
                "type": "string",
                "description": (
                    "schedule_kind=at 时的未来绝对时间（ISO-8601，带时区，如 2026-12-11T09:00:00+08:00）；"
                    "不要传时长或相对秒数。"
                ),
                },
                "after_seconds": {
                "type": "integer",
                "minimum": 1,
                "maximum": 31622400,
                "description": (
                    "schedule_kind=at 时距现在的秒数，用于「X 分钟后提醒我」；"
                    "宿主换算成绝对时间保存。"
                ),
                },
                "every_seconds": {"type": "integer", "minimum": 60, "description": "every 的间隔秒数，最少 60；「挂了早点告诉我」用 60 或 300。"},
                "anchor_at": {"description": "every 的可选锚点时间。"},
                "cron": {"type": "string", "description": "五段 cron（分 时 日 月 周），按 timezone 解释。每天9点：0 9 * * *；只在工作日9点：0 9 * * 1-5（法定节假日不会自动跳过）。"},
                "timezone": {"type": "string", "description": "IANA 时区。一般不传：宿主按本人设置的时区（没设置就用服务器所在时区）解释；用户明确说了别的时区（如「北京时间」「纽约时间」）才传，不要自己猜。"},
                "misfire_grace_seconds": {"type": "integer", "minimum": 0, "maximum": 604800, "description": "错过后允许补执行的秒数。"},
                "notice_policy": {"type": "object", "description": "创建或更新监控的提醒。只改给出的开关，需要本人决定时仍会询问。",
                    "properties": {
                        "notify_on_failure": {"type": "boolean", "description": "确定失败时提醒，默认开启。"},
                        "notify_on_recovery": {"type": "boolean", "description": "从失败恢复时提醒，默认开启。"}},
                    "additionalProperties": False},
                "policy": {"type": "object", "description": "可选运行策略；不提供保持原行为。超宽限可跳过或合并补一次，失败只影响以后周期，不重放已执行动作。",
                    "properties": {
                        "misfire": {"type": "string", "enum": ["skip", "coalesce"], "description": "错过执行窗口后的处理策略：skip 跳过逾期周期，coalesce 合并补跑一次。"},
                        "queue_timeout_seconds": {"type": "integer", "minimum": 0, "maximum": 604800, "description": "预留后最长排队时间；0 不限制。"},
                        "failure_pause_after": {"type": "integer", "minimum": 0, "maximum": 604800, "description": "连续失败多少次后暂停；0 不自动暂停。"},
                        "failure_backoff_seconds": {"type": "integer", "minimum": 0, "maximum": 604800, "description": "连续失败指数退避基数，最长七天；0 不退避。"},
                        "on_failure": {
                            "type": ["object", "null"],
                            "description": "可选：连续失败后的单次调查与单次重试策略，或传 null 关闭。",
                            "properties": {
                                "investigate": {"type": "boolean", "description": "达到连续失败次数后是否自动触发一次只读 failure_investigation。"},
                                "after_failures": {"type": "integer", "minimum": 1, "maximum": 100, "description": "触发 failure_investigation 的连续失败阈值（1 到 100，默认 1）。"},
                                "retry_once": {"type": "boolean", "description": "首次确定失败 (failed，不含 unknown) 且任务仍激活时是否自动延迟重试 1 次。"},
                                "prompt": {"type": "string", "maxLength": 2000, "description": "可选：failure_investigation 专属只读调查提示词（最多 2000 字符）。"},
                            },
                            "additionalProperties": False,
                        },
                    },
                    "additionalProperties": False},
                "skill_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 32, "description": "固定到计划的当前可用 Skill 稳定 ID。"},
                "rules": subschemas["rules"],
                "rule_id": {"type": "string", "description": "多规则监控 run_now 必须选择准确规则编号。"},
                "execution": subschemas["execution"],
                "execution_target": subschemas["execution_target"],
                "precheck": PRECHECK_SCHEMA,
                "postcheck": POSTCHECK_SCHEMA,
                "delivery": subschemas["delivery"],
                "delivery_policy": subschemas["delivery_policy"],
                "notify_mode": {"enum": ["origin", "local", "none"], "description": "旧通知模式输入，与delivery_policy冲突时拒绝。"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "description": "list/history 的返回条数；search 最多返回几条（默认 8）。"},
                "status": {
                    "type": ["string", "array"],
                    "items": {
                        "type": "string",
                        "enum": ["queued", "claimed", "running", "waiting", "done", "failed", "unknown", "cancelled", "skipped", "superseded"],
                    },
                    "description": "history 过滤状态，可传单个状态字符串或状态数组。",
                },
                "since": {"type": "string", "description": "history 过滤起始时间（ISO-8601 字符串，ended_at >= since）。"},
                "until": {"type": "string", "description": "history 过滤结束时间（ISO-8601 字符串，ended_at <= until）。"},
                "trigger": {"type": "string", "description": "history 过滤触发类型（如 due、manual、event、failure_investigation、failure_retry）。"},
                "metadata_only": {"type": "boolean", "description": "list/get/history/status 只输出状态、时间和编号，排除名字、提示词、回复预览及原始错误正文。"},
                **_shadow_schema_properties(),
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="orchestration",
            use_cases=(
                "用户要求稍后提醒或每天每周定时执行",
                "查看、修改、暂停、恢复或删除自己的定时任务",
                "立即试跑已有定时任务或查看历史结果",
                "在已授权群内订阅引用的机器人后续消息，交原监控分析并按规则通知",
            ),
            avoid_when=(
                "当前长任务里等后台进程结束用 process_session 的 wait，不要为纯等待建监控",
                "用户没有要求跨当前执行轮持续存在时不要创建计划",
                "不能指定其他用户、群或任意会话",
                "仅需注册/维护单次脚本或多步可恢复工作流（不登记未来定时或群事件订阅）时用 scripts / workflows",
                "仅需在当前回合把多个工具调用按依赖一次性串联执行时用 tool_program",
            ),
            keywords=("提醒", "定时", "schedule", "cron", "每天", "每周", "稍后", "周期任务", "监控", "消息订阅", "机器人消息"),
            examples=(
                '{"action":"create","name":"稍后提醒","prompt":"提醒用户检查备份","description":"90 秒后提醒用户检查备份，只提醒一次。","schedule_kind":"at","after_seconds":90,"delivery":{"mode":"origin"}}',
                '{"action":"create","name":"周报提醒","prompt":"整理本周项目进展并发给我","description":"每周五 18 点整理本周项目进展并发回原会话。","schedule_kind":"cron","cron":"0 18 * * 5","delivery":{"mode":"origin"}}',
                '{"action":"create","name":"资料更新","prompt":"汇总资料变化","description":"每 10 分钟先检查 source.txt 是否变化，变化时汇总差异，只记内部结果。","schedule_kind":"every","every_seconds":600,"precheck":{"tool_name":"read_file","arguments":{"path":"source.txt"}}}',
                '{"action":"list"}',
                '{"action":"pause","job_id":"job_..."}',
                '{"action":"shadow_status","job_id":"job_..."}',
            ),
            # 又大又少用：开关 tool_default_deferral_enabled 打开时前台回合不发 Schema，目录索引留下面这句用途，用到时 tool_search 加载。
            default_deferred=True,
            deferred_summary=f"监控改回去用revert；已授权飞书群成员/机器人event_source。{file_event_limit}，同意定时轮询后再创建",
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
                        ("delete", "dangerous"),
                        ("takeover", "mutating"),
                        ("execution", "read_only"),
                        ("cancel", "dangerous"),
                        ("recover", "mutating"),
                        ("run_now", "dangerous"),
                        ("shadow_start", "mutating"),
                        ("shadow_status", "read_only"),
                        ("shadow_stop", "mutating"),
                        ("shadow_rollback", "mutating"),
                    ),
                ),),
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
        if action == "update_delivery" and set(params) - {"action", "job_id", "expected_version", "delivery", "delivery_policy",
                "notify_mode", "metadata_only", "__tool_call_id", "__run_scope"}:
            return _error("update_delivery 只能修改通知策略", "SCHEDULE_DELIVERY_UPDATE_FIELDS_INVALID")
        repository = getattr(self.agent, "scheduler_repository", None)
        if repository is None:
            return _error("当前 owner 的 scheduler 未装配", "TOOL_UNAVAILABLE", metadata_only=metadata_only)
        if action in ('create', 'update'):
            params, ignored_pin = _without_target_pins(params)
        else:
            ignored_pin = False
        try:
            outcome = self._execute(repository, action, params)
            if ignored_pin:
                note = "已忽略 pinned_version：监控每轮都使用目标的最新内容"
                payload = {**json.loads(outcome.output), "execution_target_note": note}
                return replace(outcome, output=json.dumps(payload, ensure_ascii=False),
                               result_envelope={**outcome.result_envelope, "execution_target_note": note})
            return outcome
        except SchedulerRecentMonitorExists as exc:
            return _recent_monitor_error(exc)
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
                             next_action=getattr(exc, "next_action", ""))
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
                metadata_only=metadata_only,
                exception_type=type(exc).__name__,
            )
            outcome.result_envelope.update({key: exc.details[key] for key in (
                "asset_batch_pending", "next_action",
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
        if action == "search":
            if not str(params.get("query") or "").strip():
                return _error('search 需要 query：用一句话写要找的监控，中文即可，例如 query="周报"。', 'TOOL_INVALID_ARGUMENTS')
            return _success(action, {"jobs": _search_monitors(self.agent, repository, params)})
        if action == "list":
            jobs, errors = repository.list_jobs()
            jobs = _visible_jobs(self.agent, jobs)
            active_runs, run_errors = repository.active_runs_by_job()
            blocks = read_description_blocks(repository.root, [str(job["job_id"]) for job in jobs[:_limit(params)]],
                                             owner=repository.owner)
            return _success(
                action,
                {
                    "jobs": [
                        _with_monitor_list_fields(_job_projection(
                            job,
                            include_prompt=False,
                            metadata_only=metadata_only,
                            active_run=active_runs.get(str(job["job_id"])),
                        ), job, blocks.get(str(job["job_id"])), metadata_only=metadata_only)
                        for job in jobs[:_limit(params)]
                    ],
                    "total": len(jobs),
                    "has_more": len(jobs) > _limit(params),
                    "load_error_codes": [*errors, *run_errors],
                },
            )
        job_id = str(params.get("job_id") or "").strip()
        if action not in {"create"} and not job_id:
            return _error("job_id 必填", "TOOL_INVALID_ARGUMENTS")
        if action != "create" and not _visible_jobs(self.agent, [repository.get_job(job_id, include_deleted=action == 'delete')]):
            return _error("目标监控不属于当前发起人，已拒绝操作", "SCHEDULER_NOT_AUTHORIZED")
        if action not in {'create', 'get', 'history', 'execution', 'delete', 'cancel', 'takeover', 'recover', 'shadow_status'}:
            from .control import authorize_job
            if self._host_authorizer is not None:
                self._host_authorizer(repository.get_job(job_id), action)
            else:
                thread_id, _task = _conversation_scope(self.agent)
                authorize_job(repository, repository.get_job(job_id, include_deleted=action == 'delete'),
                    resolve_host_actor(self.agent, thread_id), home_root=getattr(getattr(self.agent, 'home_paths', None), 'root', None),
                    agent=self.agent, operation=action, host_foreground_interactive=self._foreground_admin())
        if action in _SHADOW_ACTIONS:
            return self._shadow(repository, action, job_id, params)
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
            return _success(action, inspect_monitor_execution(self.agent, repository, job_id,
                actor=resolve_host_actor(self.agent, thread_id)))
        if action == "get":
            active_runs, run_errors = repository.active_runs_by_job()
            job = _visible_jobs(self.agent, [repository.get_job(job_id)])[0]
            detail = _with_monitor_detail(repository, job, _job_projection(
                job, include_prompt=True, metadata_only=metadata_only,
                active_run=active_runs.get(str(job["job_id"])),
            ), include_history=True, metadata_only=metadata_only)
            if not metadata_only:
                _label_job_targets(detail)
            return _success(
                action,
                {
                    "job": detail,
                    "load_error_codes": run_errors,
                },
            )
        if action == "history":
            statuses = _parse_history_statuses(params.get("status"))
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
        targets = params.get("credential_targets") if action in {"create", "update"} else None
        if targets is not None:
            targets = _credential_targets(targets)
            if isinstance(targets, ToolHandlerOutcome):
                return targets
            params = {key: value for key, value in params.items() if key != "credential_targets"}
            if action == "update" and not any(key in params for key in _UPDATE_FIELD_KEYS) and not asset_input["present"]:
                job = repository.get_job(job_id)
                outcome = _success(action, {"job": _job_projection(job, include_prompt=True),
                                            "settings_summary": _settings_summary(self.agent, job)})
                return _with_credential_targets(self.agent, outcome, job_id, targets)
        prepared = prepare_event_sources(self.agent, params) if action in {'create', 'update'} else None
        with _monitor_work_guard(self.agent, action):
            if action == "create":
                outcome = self._create(repository, params, prepared, asset_input)
            else:
                outcome = self._mutate_existing(repository, action, params, prepared, asset_input)
        if targets is not None and outcome.ok:
            outcome = _with_credential_targets(self.agent, outcome, job_id or json.loads(outcome.output)["job"]["job_id"], targets)
        return _with_creator_display(self.agent, outcome)

    # LLM: 已过原可见性与（写动作）原 update 同一授权；会改监控的 shadow_start（到点自动切换）与 shadow_rollback 另走与
    #   update 相同的群监控能力门，权限规则不放宽。影子只登记/停止/回退，不即时运行，模型调用只在后台影子工位。
    # 函数用途: 执行 shadow_start/shadow_status/shadow_stop/shadow_rollback 并返回影子状态视图。
    def _shadow(self, repository, action: str, job_id: str, params: dict[str, object]) -> ToolHandlerOutcome:
        from . import monitor_shadow
        from .shadow_policy import ShadowInputError

        try:
            with _monitor_work_guard(self.agent, 'update' if action in {'shadow_start', 'shadow_rollback'} else action):
                if action == "shadow_start":
                    view = monitor_shadow.shadow_start(self.agent, repository, job_id, params)
                elif action == "shadow_status":
                    view = monitor_shadow.shadow_status(self.agent, repository, job_id)
                elif action == "shadow_stop":
                    view = monitor_shadow.shadow_stop(self.agent, repository, job_id)
                else:
                    view = monitor_shadow.shadow_rollback(self.agent, repository, job_id)
        except ShadowInputError as exc:
            return _error(str(exc), exc.code, exception_type=type(exc).__name__, next_action=_shadow_next_action(exc.code))
        return _success(action, {"shadow": view})

    # LLM: 已核原 job/creator 后才持群新工作门；写入沿原 CAS，未知编号不触发 provider 查询或泄露其它 owner。
    # 函数用途: 执行已授权监控变更；显式整体通知更新清除旧规则覆盖，只改未来策略，不重置执行统计。
    def _mutate_existing(self, repository, action, params, prepared, asset_input=None):
        job_id = str(params.get('job_id') or '').strip()
        if action == "run_now":
            from .control import reserve_requested_run
            run = reserve_requested_run(self.agent, repository, job_id, rule_id=str(params.get("rule_id") or ""))
            return _success(action, {"run": _run_projection(run)})
        expected_version = _expected_version(params)
        if isinstance(expected_version, ToolHandlerOutcome):
            return expected_version
        if action == "pause":
            job = repository.pause_job(job_id, expected_version=expected_version)
        elif action == "resume":
            job = repository.resume_job(job_id, expected_version=expected_version)
        elif action in {'delete', 'takeover', 'cancel', 'recover'}:
            return self._control_existing(repository, action, job_id, expected_version)
        else:
            patch = self._update_patch(params, prepared)
            if isinstance(patch, ToolHandlerOutcome):
                return patch
            change = _update_asset_change(asset_input) if action == "update" else None
            if not patch and not (change is not None and (change.description or change.uses is not None
                                                          or change.allow_self_repair is not None)):
                return _error("update 至少需要一个可修改字段", "TOOL_INVALID_ARGUMENTS")
            if "delivery" in patch and "rules" not in patch and (action == "update_delivery"
                    or "delivery_policy" in params or "notify_mode" in params):
                from .monitor_state import _RUNTIME_FIELDS
                current = repository.get_job(job_id)
                if current.get("rules"):
                    patch["rules"] = [{key: value for key, value in rule.items()
                        if key not in _RUNTIME_FIELDS and key != "delivery"} for rule in current["rules"]]
            if not patch and change.uses is None and change.allow_self_repair is None:
                set_monitor_description(repository, job_id, change.description, by_kind="agent",
                                        change_summary="仅更新描述", expected_version=expected_version)
                job = repository.get_job(job_id)
            else:
                job = repository.update_job(
                    job_id,
                    patch=patch,
                    expected_version=expected_version,
                    asset_change=change,
                )
            if change is not None:
                return _monitor_write_success(self.agent, repository, action, job, change.description,
                                              warn=asset_input["present"])
        return _success(action, {"job": _job_projection(job, include_prompt=True)})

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
            return _success(action, {**facts, 'job': _job_projection(facts['job'], include_prompt=True)})
        job = takeover_notifications(self.agent, repository, job_id, expected_version, actor)
        return _success(action, {'job': _job_projection(job, include_prompt=True)})

    # LLM: 锁外事件证明与锁内群授权仍守原门；job source沿原ExecutionOrigin/typed actor规范，工作任务编号仅作原执行审计。
    # 函数用途: 保存原聊天来源与后台位置，认证目标在创建线程前验证；非法策略不留下空后台线程。
    def _create(self, repository, params: dict[str, object], prepared, asset_input) -> ToolHandlerOutcome:
        description = asset_input["description"]
        name = str(params.get("name") or "").strip()
        prompt = str(params.get("prompt") or "").strip()
        rules = prepared.rules
        target, _definition = resolve_execution_target(self.agent, params.get('execution_target'))
        if target is not None:
            if rules is not None:
                raise ScheduleValidationError('多规则请在每条规则内指定 execution_target')
            prompt = prompt or name
        if rules is not None:
            for rule in rules:
                validate_execution_for_agent(self.agent, rule["execution"])
                if rule.get('execution_target') is not None:
                    rule['execution_target'], _definition = resolve_execution_target(self.agent, rule['execution_target'])
        if not name or (rules is None and (not prompt or not str(params.get("schedule_kind") or "").strip())):
            return _error("create 必须提供 name、prompt、schedule_kind", "TOOL_INVALID_ARGUMENTS")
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
        schedule = rules[0]["schedule"] if rules else prepared.schedule or _schedule_from_params(self.agent, params, now=current)
        execution = validate_execution_for_agent(self.agent, params.get("execution"))
        policy = normalize_policy(params.get("policy"))
        precheck = normalize_precheck(params.get("precheck"))
        postcheck = normalize_postcheck(params.get("postcheck"))
        delivery = validate_delivery_targets(self.agent, creation_delivery(self.agent, thread_id, delivery_from_params(params)))
        from .execution_policy import schedule_execution_thread, schedule_source_thread_id

        source_thread_id = schedule_source_thread_id(self.agent, thread_id)
        creator = _creator_identity(self.agent, thread_id)
        source_request_id = _source_request_id(self.agent, params)
        guard = RecentMonitorGuard(_recent_monitor_window_seconds(self.agent), _turn_id(self.agent))
        # 请求号重放（含升级前发出的同一工具调用）照旧返回原监控，不受描述必填与 R1 守卫影响；守卫命中在建立后台
        # 执行线程之前拒绝，仓库写锁内仍按同一规则复核。
        replayed, candidates = monitor_create_precheck(
            repository, source_request_id=source_request_id, source_thread_id=source_thread_id, creator=creator,
            guard=guard, now=current, check_recent=not asset_input["creation_basis"])
        if not replayed and not (isinstance(description, str) and description.strip()):
            raise AssetDescriptionError("ASSET_DESCRIPTION_STALE",
                                        "create 必须同时提供 description：给人看的完整逻辑说明（做什么、何时、怎么判断、通知谁），最多 4000 字")
        if candidates:
            raise SchedulerRecentMonitorExists(recent_monitor_rows(repository, candidates))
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
                precheck=precheck,
                postcheck=postcheck,
                delivery=delivery,
                rules=rules,
                creator=creator,
                execution_target=target,
                asset_change=MonitorAssetChange(description=description, uses=asset_input["uses"],
                                                rule_uses=asset_input["rule_uses"],
                                                creation_basis=asset_input["creation_basis"], recent_guard=guard,
                                                allow_self_repair=asset_input["allow_self_repair"]),
            )
        )
        outcome = _monitor_write_success(self.agent, repository, "create", job, description, warn=not deduped)
        payload = json.loads(outcome.output)
        payload["deduplicated"] = deduped
        return replace(outcome, output=json.dumps(payload, ensure_ascii=False))

    # LLM: 只更新显式字段，事件来源使用同次锁外网络预检；已预留run保持原冻结策略，写入仍持原群权限锁。
    # 函数用途: 将公开policy别名转换成唯一delivery字段，并在原CAS前验证目标，保留null关闭预检的含义。
    def _update_patch(self, params: dict[str, object], prepared) -> dict[str, object] | ToolHandlerOutcome:
        patch: dict[str, object] = {}
        for key in ("name", "prompt", "misfire_grace_seconds", "policy", "notice_policy", "execution", "execution_target", "precheck", "postcheck", "delivery", "rules"):
            if key in params:
                patch[key] = params[key]
        delivery = delivery_from_params(params)
        if delivery is not None:
            patch["delivery"] = validate_delivery_targets(self.agent, delivery)
        if "execution" in patch:
            patch["execution"] = validate_execution_for_agent(self.agent, patch["execution"])
        if 'execution_target' in patch:
            patch['execution_target'], _definition = resolve_execution_target(self.agent, patch['execution_target'])
        if "rules" in patch:
            patch["rules"] = prepared.rules
            for rule in patch['rules']:
                if rule.get('execution_target') is not None:
                    rule['execution_target'], _definition = resolve_execution_target(self.agent, rule['execution_target'])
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


# LLM: 只给出按错误码可执行的下一步，不复述参数正文。
# 函数用途: 影子动作失败时告诉模型怎么改。
def _shadow_next_action(code: str) -> str:
    return {
        "SCHEDULER_SHADOW_CANDIDATE_UNSUPPORTED": "先用 workflows 把逻辑做成工作流并 publish，再用返回的版本号 shadow_start。",
        "SCHEDULER_SHADOW_UNSUPPORTED": "不要为此另建或拆分监控（一次需求一个监控）；如实告诉用户多规则监控暂不能影子切换。",
        "SCHEDULER_SHADOW_EXISTS": "用 shadow_status 查看当前影子；要换候选先 shadow_stop，已切换的先决定是否 shadow_rollback。",
        "SCHEDULER_SHADOW_SANDBOX_UNAVAILABLE": "把该步骤策略改为 replay 或 block 后重试。",
        "SCHEDULER_SHADOW_ROLLBACK_REFUSED": "用 get 查看当前逻辑与描述，确需恢复时用 update 显式修改并给出新描述。",
    }.get(code, "按错误说明修正参数后重试；用 shadow_status 查看影子状态。")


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
    if saved['rules'] is None:
        definition = {key: saved[key] for key in ('prompt', 'schedule', 'execution_target', 'precheck', 'postcheck')}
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
        uses=saved['uses'], rule_uses={r['id']: saved['rule_uses'].get(r['id'], []) for r in saved['rules'] or []},
        restore_single=restore_single, reverted_revision=snapshot['revision'])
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


# LLM: 与 skill_search 同一套打分（capability.router.rank_cards），名称、别名、描述参与；只读，只给最相关的几条。
# 函数用途: 按一句话查询给本人可见的监控排序，返回 [{job_id, alias, name, status, description, score}]。
def _search_monitors(agent, repository, params: dict[str, object]) -> list[dict[str, object]]:
    from ..capability.router import CapabilityCard, rank_cards

    query = str(params.get("query")).strip()
    jobs = _visible_jobs(agent, repository.list_jobs()[0])
    blocks = read_description_blocks(repository.root, [str(job["job_id"]) for job in jobs], owner=repository.owner)
    cards = {str(job["job_id"]): CapabilityCard(
        id=str(job["job_id"]), kind="monitor", name=str(job.get("name") or job["job_id"]),
        description=description_view(blocks.get(str(job["job_id"])))["text"] or str(job.get("prompt") or "")[:400],
        keywords=[str(job.get("alias") or "")]) for job in jobs}
    status = {str(job["job_id"]): str(job.get("status") or "") for job in jobs}
    limit = max(1, min(int(params.get("limit") or 8), 50))
    return [{"job_id": hit.card.id, "alias": hit.card.keywords[0], "name": hit.card.name, "status": status[hit.card.id],
             "description": hit.card.description[:200], "score": round(hit.score, 1)}
            for hit in rank_cards(query, cards.values())[:limit]]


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


# LLM: 本轮请求号只取宿主运行参数，与 _source_request_id 同源，不读模型参数。
# 函数用途: 取得当前轮次编号，供 R1 守卫判断"同一轮"。
def _turn_id(agent: object) -> str:
    return str(getattr(getattr(agent, "_current_run_params", None), "request_id", "") or "").strip()


# LLM: 窗口走参数中心（/settings 可调）；缺失或非法值回到规范默认，0 表示只拦同一轮。
# 函数用途: 读取 R1 守卫的时间窗秒数。
def _recent_monitor_window_seconds(agent: object) -> int:
    from ..settings.defaults import config_value_or_default, default_config_int

    value = config_value_or_default(getattr(agent, "config", None), "scheduler_recent_monitor_window_seconds")
    if isinstance(value, bool) or type(value) is not int or value < 0:
        return default_config_int("scheduler_recent_monitor_window_seconds", minimum=0)
    return value


# LLM: 只把 description/uses/new_monitor_basis 与规则内 uses 从参数拆出，规则其余字段原样交原校验；形状和长度错误在任何写入前拒绝。
# 函数用途: 拆分并规范化一次 create/update 的监控资产输入，返回(资产输入, 去掉这些键后的参数)。
def _monitor_asset_input(action: str, params: dict[str, object]) -> tuple[dict[str, object], dict[str, object]]:
    cleaned = {key: value for key, value in params.items()
               if key not in {"description", "uses", "new_monitor_basis", "allow_self_repair"}}
    if "notice_policy" in cleaned:
        cleaned["notice_policy"] = notice_switch_patch(cleaned["notice_policy"])
    allow_self_repair = params.get("allow_self_repair")
    if allow_self_repair is not None and type(allow_self_repair) is not bool:
        raise MonitorAssetInputError("TOOL_INVALID_ARGUMENTS", "allow_self_repair 必须是 true 或 false")
    description = params.get("description")
    if description is not None:
        # 只校验类型、非空与 4000 字上限，结果不落盘；真正写入在原仓库写锁内。
        apply_description(None, description, by_kind="agent")
    if action != "create" and params.get("new_monitor_basis") is not None:
        raise MonitorAssetInputError("TOOL_INVALID_ARGUMENTS", "new_monitor_basis 只用于 create")
    rule_uses = None
    if isinstance(params.get("rules"), list):
        rules, rule_uses = [], {}
        for rule in params["rules"]:
            if isinstance(rule, dict) and "uses" in rule:
                key = str(rule.get("id") or "")
                rule_uses[key] = normalize_uses(rule["uses"], field_name=f"rules[{key}].uses")
                rule = {name: value for name, value in rule.items() if name != "uses"}
            rules.append(rule)
        cleaned["rules"] = rules
    asset_input = {"description": description, "uses": normalize_uses(params["uses"]) if "uses" in params else None,
                   "rule_uses": rule_uses, "creation_basis": normalize_creation_basis(params.get("new_monitor_basis")),
                   "allow_self_repair": allow_self_repair,
                   "present": description is not None or "uses" in params or bool(rule_uses) or allow_self_repair is not None}
    return asset_input, cleaned


# LLM: 工具 update 一律开启 R2；描述为空视为未提供，由仓库写锁内按改前改后的逻辑投影裁决。
# 函数用途: 把 update 的资产输入转成仓库写事务使用的变更值。
def _update_asset_change(asset_input: dict[str, object] | None) -> MonitorAssetChange:
    asset_input = asset_input or {}
    return MonitorAssetChange(description=asset_input.get("description"), require_description=True,
                              uses=asset_input.get("uses"), rule_uses=asset_input.get("rule_uses"),
                              allow_self_repair=asset_input.get("allow_self_repair"))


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


# LLM: 写入前拒绝，effect_outcome=not_started；候选与两种做法同时放进回执正文和结构化信封。
# 函数用途: 生成 SCHEDULER_RECENT_MONITOR_EXISTS 工具回执。
def _recent_monitor_error(exc: SchedulerRecentMonitorExists) -> ToolHandlerOutcome:
    candidates = exc.details["recent_monitors"]
    outcome = _error(str(exc), exc.error_code, next_action=str(exc.details["next_action"]))
    body = {**json.loads(outcome.output), "error_code": exc.error_code, "recent_monitors": candidates}
    return replace(outcome, output=json.dumps(body, ensure_ascii=False),
                   result_envelope={**outcome.result_envelope, "recent_monitors": candidates})


# LLM: 描述版本是数字，纯元数据模式也给；预览正文只在普通模式给。
# 函数用途: 给 list 的单行投影补描述预览、描述版本和逻辑版本。
def _with_monitor_list_fields(projection: dict[str, object], job: dict[str, object], block, *,
                              metadata_only: bool) -> dict[str, object]:
    fields = monitor_list_fields(job, block)
    if metadata_only:
        fields.pop("description")
    projection.update(fields)
    return projection


# LLM: 只读一个描述旁路文件；规则级 uses 放进各规则投影，纯元数据模式只补逻辑版本和描述版本两个数字。
# 函数用途: 给 get/create/update 的监控投影补描述、逻辑版本、uses 与新建依据。
def _with_monitor_detail(repository, job: dict[str, object], projection: dict[str, object], *, include_history: bool,
                         metadata_only: bool = False) -> dict[str, object]:
    block = read_description_block(repository.root, str(job["job_id"]), owner=repository.owner)
    if metadata_only:
        projection.update(logic_version=monitor_logic_version(job), description_revision=description_view(block)["revision"])
        return projection
    projection.update(monitor_detail_fields(job, block, include_history=include_history))
    rule_uses = declared_rule_uses(job)
    for rule in projection.get("rules") or ():
        rule["uses"] = rule_uses.get(str(rule.get("id") or ""), [])
    return projection


# LLM: 提示只在本次确实写了描述或 uses 时计算，资产目录每次调用只读一次；提示不阻断、不回滚已提交的写入。
# 函数用途: 生成 create/update 成功回执（含描述字段与非阻断 warnings）。
def _monitor_write_success(agent, repository, action: str, job: dict[str, object], description, *, warn: bool) -> ToolHandlerOutcome:
    projection = _with_monitor_detail(repository, job, _job_projection(job, include_prompt=True), include_history=False)
    payload: dict[str, object] = {"job": projection, "settings_summary": _settings_summary(agent, job)}
    if warn:
        warnings = monitor_reference_warnings(agent, job, projection.get("description") or description or "")
        if warnings:
            payload["warnings"] = warnings
    return _success(action, payload)


def _without_target_pins(params):
    """清理旧模型调用的目标选择器，同时保留原始参数对象。"""
    rows = [params, *(params.get('rules') if isinstance(params.get('rules'), list) else [])]
    if not any(isinstance(row, dict) and isinstance(row.get('execution_target'), dict)
               and 'pinned_version' in row['execution_target'] for row in rows):
        return params, False
    cleaned = deepcopy(params)
    for row in [cleaned, *(cleaned.get('rules') if isinstance(cleaned.get('rules'), list) else [])]:
        if isinstance(row, dict) and isinstance(row.get('execution_target'), dict):
            row['execution_target'].pop('pinned_version', None)
    return cleaned, True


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
    return f'{summary}。{failure}，{recovery}。{unknown}。{destinations}。'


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


# LLM: 白名单投影原 job 与 active run；metadata_only 不读取 name/prompt/skill_refs，不从正文推导状态。
# 函数用途: 展示唯一delivery策略及delivery_policy公开别名；元数据模式不公开目标地址。
def _job_projection(
    job: dict[str, object],
    *,
    include_prompt: bool,
    active_run: dict[str, object] | None = None,
    metadata_only: bool = False,
) -> dict[str, object]:
    from .policy import normalize_policy

    rules = job.get("rules") or []
    # 单规则监控的运行状态只在该规则上结算，历史账本的顶层可能仍是建监控时的值。
    run_state = rules[0] if len(rules) == 1 else job
    payload: dict[str, object] = {
        "job_id": job["job_id"],
        "execution_mode": "background" if normalize_execution(job.get("execution"))["mode"] == "isolated" or job.get("source_thread_id", job["thread_id"]) != job["thread_id"] else "current",
        "status": job["status"],
        "alias": job.get("alias", job["job_id"]),
        "run_count": job.get("run_count"),
        "rules": ([{key: value for key, value in rule.items() if key in {"id", "use_llm", "enabled", "next_run_at", "last_run_at", "last_run_status", "run_count"} or not metadata_only} for rule in rules]),
        "schedule": ({key: value for key, value in job.get("schedule", {}).items()
                      if key in {"kind", "at", "timezone", "every_seconds", "anchor_at", "expression"}}
                     if metadata_only else job.get("schedule")),
        "next_run_at": iso_from_timestamp(job.get("next_run_at")),
        "misfire_grace_seconds": job["misfire_grace_seconds"],
        "version": job["version"],
        "last_run_at": iso_from_timestamp(job.get("last_run_at")),
        "last_run_status": run_state.get("last_run_status") or "",
        "last_error_code": run_state.get("last_error_code") or "",
        "policy": normalize_policy(job.get("policy")),
        "notice_policy": notice_switch_settings(job),
        "execution": normalize_execution(job.get("execution")),
        "delivery": normalize_delivery(job.get("delivery")),
        "notification_binding_version": int((job.get('notification_binding') or {}).get('version') or 0),
        "precheck_enabled": job.get("precheck") is not None,
        "postcheck_enabled": job.get("postcheck") is not None,
        **({"self_heal": dict(job["attention"]["self_heal"])} if (job.get("attention") or {}).get("self_heal") else {}),
        "consecutive_failures": run_state.get("consecutive_failures", 0),
        "failure_streak": _failure_streak_projection(run_state.get("failure_streak")),
        "backoff_until": iso_from_timestamp(run_state.get("backoff_until")),
        "current_run": _run_projection(active_run, metadata_only=metadata_only) if active_run is not None else None,
    }
    if metadata_only:
        payload["delivery"] = {key: value for key, value in payload["delivery"].items() if key in {"mode", "reply_policy", "include_origin"}}
        return payload
    payload["delivery_policy"] = normalize_delivery(job.get("delivery"))
    payload["creator"] = job.get("creator")
    payload["name"] = job["name"]
    payload["creator_display"] = job.get("creator_display") or "创建者身份待核验"
    payload["precheck"] = job.get("precheck")
    payload["postcheck"] = job.get("postcheck")
    payload['execution_target'] = job.get('execution_target')
    payload['definition_generation'] = job.get('definition_generation')
    payload["skill_refs"] = job.get("skill_refs") or []
    prompt = str(job.get("prompt") or "")
    payload["prompt" if include_prompt else "prompt_preview"] = (
        prompt if include_prompt else prompt[:240]
    )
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


def _parse_history_statuses(value: object) -> tuple[str, ...]:
    """校验并规范化 schedule(action='history') 的 status 过滤参数。"""
    allowed = frozenset(
        {"queued", "claimed", "running", "waiting", "done", "failed", "unknown", "cancelled", "skipped", "superseded"}
    )
    if value is None or value == "":
        return ()
    raw_items = [value] if isinstance(value, str) else list(value) if isinstance(value, (list, tuple)) else None
    if raw_items is None:
        raise ScheduleValidationError(f"history.status 必须是字符串或状态列表，仅支持 {sorted(allowed)}")
    cleaned: list[str] = []
    for item in raw_items:
        if not isinstance(item, str) or not item.strip():
            raise ScheduleValidationError(f"history.status 元素必须是非空字符串，仅支持 {sorted(allowed)}")
        normalized = item.strip()
        if normalized not in allowed:
            raise ScheduleValidationError(f"history.status 含不支持的状态 '{normalized}'，仅支持 {sorted(allowed)}")
        if normalized not in cleaned:
            cleaned.append(normalized)
    return tuple(cleaned)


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
    return payload


_UPDATE_FIELD_KEYS = frozenset({"name", "prompt", "misfire_grace_seconds", "policy", "notice_policy", "execution", "execution_target",
                                "precheck", "postcheck", "delivery", "rules", "skill_ids", "schedule_kind", "at",
                                "after_seconds", "every_seconds", "anchor_at", "cron", "timezone", "event_source",
                                "delivery_policy", "notify_mode"})


# LLM: 只做形态校验与规范化（origin或系统别名），不读凭据、不改调度账；非法项明确拒绝不猜。
# 函数用途: 规范化监控声明的凭据目标列表。
def _credential_targets(raw):
    from ..user_space.task_credential_groups import parse_credential_target
    from ..user_space.task_credential_storage import CredentialInputError
    from ..user_space.task_credential_verification import SPACE_CREDENTIAL_JOB_TARGETS_COUNT

    if not isinstance(raw, list) or len(raw) > SPACE_CREDENTIAL_JOB_TARGETS_COUNT:
        return _error(f"credential_targets 必须是最多 {SPACE_CREDENTIAL_JOB_TARGETS_COUNT} 项的字符串数组", "TOOL_INVALID_ARGUMENTS")
    normalized: list[str] = []
    for item in raw:
        try:
            _kind, value = parse_credential_target(item)
        except CredentialInputError as exc:
            return _error(str(exc), "TOOL_INVALID_ARGUMENTS")
        if value not in normalized:
            normalized.append(value)
    return normalized


# LLM: 绑定只存目标文本（不存引用），运行时每次按当前空间池解析；预检只报告可用性与发卡指引，不阻断创建、不解密。
# 函数用途: 保存监控凭据目标并把逐项预检结果并入调度回执。
def _with_credential_targets(agent, outcome, job_id, targets):
    from ..user_space.task_credential_groups import select_space_credential, space_credential_error
    from ..user_space.task_credential_storage import CredentialInputError
    from ..user_space.task_credential_verification import bind_job_credential_targets

    bind_job_credential_targets(agent, job_id, targets)
    report = []
    for target in targets:
        try:
            selection = select_space_credential(agent, target, notify_expiry=False)
        except CredentialInputError as exc:
            report.append({"target": target, "status": "unavailable", "message": str(exc)})
            continue
        except (LookupError, OSError, RuntimeError, ValueError) as exc:
            report.append({"target": target, "status": "unavailable", "message": f"当前无法核验空间凭据（{type(exc).__name__}），运行时将重新解析。"})
            continue
        item = {"target": target, "status": selection.status, "credential_ref": selection.credential_ref,
                "selection_reason": selection.reason}
        if selection.status != "selected":
            error = space_credential_error(selection)
            item.update(message=str(error), card_guidance=error.diagnostic.get("card_guidance", ""))
        report.append(item)
    payload = json.loads(outcome.output)
    payload["credential_targets"] = report
    return replace(outcome, output=json.dumps(payload, ensure_ascii=False),
                   result_envelope={**outcome.result_envelope, "credential_targets": report})


def _success(action: str, payload: dict[str, object]) -> ToolHandlerOutcome:
    return ToolHandlerOutcome(
        "schedule",
        True,
        json.dumps({"ok": True, "action": action, **payload}, ensure_ascii=False),
        result_envelope={"settings_summary": payload["settings_summary"]} if "settings_summary" in payload else {},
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
