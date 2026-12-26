# LLM: 统一审计工具：以后新的审计主题一律加进 topic 枚举与 _TOPIC_COLLECTORS，不再为每类审计新建工具。
#   权限：当前 owner 的 audit_allowed（管理员可关，读失败按不允许）；scope=all_owners 另要求当前 owner 是本机管理员且
#   管理员自己开启了 cross_owner_audit_allowed（owner_admin_controls）。owner 与会话身份只来自宿主解析的 home_paths 与
#   运行上下文，不接受模型给的 owner/thread。只读权威结构化记录（设置读取、model_usage 账本、Gateway 请求记录），
#   不 grep 日志、不读正文。子代理不可用。各主题收集器自带 sources。改动须同步 decision_audit、request_audit_records、
#   audit_requests_topic、错误码块与 test_decision_audit_controls、test_audit_requests_topic。
# 模块用途: 让用户和 my-agent 查询自己的决策使用与请求成败（管理员许可时可查全部用户），回答"调没调、成没成、为什么失败"。
from __future__ import annotations

import json
import time
from dataclasses import KW_ONLY, dataclass
from types import SimpleNamespace

from ..common.opaque_id import is_opaque_id
from ..runtime_context import current_subagent_run_id
from .models import (
    BaseTool,
    ConcurrencyPolicy,
    EffectResolverPolicy,
    OutputPolicy,
    ResourceScopePolicy,
    SandboxPolicy,
    ToolAvailability,
    ToolHandlerOutcome,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
)

TOOL_NAME = "audit_records"
_TOPICS = ("decision", "requests", "message_lifecycle", "tool_calls")
_SCOPES = ("current_thread", "owner", "all_owners")
_DEFAULT_HOURS, _MAX_HOURS = 24, 24 * 30
_DEFAULT_LIMIT, _MAX_LIMIT = 20, 100
# 跨用户审计一次最多覆盖的用户数
_MAX_OWNERS_COUNT = 64

# 指标口径随真实回执交付；每次返回副本，不让调用方污染后续查询。
_REQUEST_FIELD_GLOSSARY = {
    "send_intent_uncertain": "选模型已采用、只记发送意图，设计上不随请求结束结清，带 status_note；实际用了哪个模型以 usage 为准。",
}
_DECISION_FIELD_GLOSSARY = {
    **_REQUEST_FIELD_GLOSSARY,
    "jev_failures": "请求发出去之后失败或超时的次数，算 Jev 失败率只用它。",
    "not_sent_calls": "只统计建了调用记录、却一次 HTTP 尝试都没有的调用，如 admission_busy、发送前期限用完。",
    "input_tokens_estimated_unfinished": "未完成调用发送前的本地估算，不是供应商回报。",
    "points.not_sent": "没发出去的结果单列在 not_sent，不计入超时率和失败率；还包括根本没建调用记录的冷却、budget_exhausted 等，通常比用量里的 not_sent_calls 大，两者范围不同，不要对比或相加。",
    "status=skipped": "已到触发点但被条件挡下。",
    "reason=privacy_url": "要外发的材料含带查询串的 URL。",
    "point_diagnostics": "enabled 为是否开启，reached 为最近检查次数，called 为真正调用次数；note 是点位适用范围，如选模型只在经 Gateway 的对话里判断。",
    "point_diagnostics.covered": "covered=false 表示还没统计未触发原因，不要说成 0 次。",
    "not_called.label": "没调用原因的大白话标签；调用 0 次不代表没接线，直接用这些 label 说明最近为什么没触发。",
}


# LLM: 一次审计已校验的结构化参数：thread_id 只在 scope=current_thread 时取自宿主运行上下文，其余为空；since 为时间窗起点。
# 类用途: 在各审计主题收集器之间传递同一份请求参数。
@dataclass(frozen=True)
class AuditQuery:
    topic: str
    scope: str
    thread_id: str
    since: float
    limit: int
    _: KW_ONLY
    request_id: str = ""
    error_code: str = ""
    channel: str = ""
    until: float | None = None
    cursor: str = ""
    message_ref: str = ""
    request_ref: str = ""
    tool_name: str = ""
    status: str = ""
    min_duration_ms: float | None = None


# LLM: 线程只取宿主运行上下文（与 user_config 同一裁决函数），不接受模型参数；没有可信会话时返回空。
# 函数用途: 取得当前可信会话编号，供 scope=current_thread 使用。
def _trusted_thread(agent: object) -> str:
    from .user_config_tool import _decision_thread_scope

    return _decision_thread_scope(agent)[0]


# 观察来自请求索引，可能根本没有模型用量。仅按该页实际遇到的编号查询，保留原先同名后户覆盖前户的顺序。
class _ObservationOwners(dict):
    # 函数用途: 只持有本次授权的会话读口和本页已核归属。
    def __init__(self, stores):
        super().__init__()
        self.stores = stores
        self.absent = set()

    # 函数用途: 请求索引先用允许的户集合过滤显式归属，不展开会话编号。
    def values(self):
        return self.stores.keys()

    # 函数用途: 老请求按认领的线程编号核对，缺失、未发表和坏记录都不授权。
    def get(self, key, default=None):
        if super().__contains__(key):
            return super().__getitem__(key)
        if key not in self.absent and is_opaque_id(key, kind="thread_id"):
            for owner_id, threads in reversed(self.stores.items()):
                thread, error = threads.load_report(key)
                if thread is not None and not error:
                    self[key] = owner_id
                    return owner_id
            self.absent.add(key)
        return default

    # 函数用途: 已有显式归属的请求也要按线程再核对一次。
    def __contains__(self, key):
        return self.get(key) is not None

    # 函数用途: 复用本页已核对的归属，未获授权的编号保持映射缺项。
    def __missing__(self, key):
        owner = self.get(key)
        if owner is None:
            raise KeyError(key)
        return owner


# LLM: 其它 owner 的宿主只带 home/config/会话库与共享能力配置，不物化冷 Agent、不创建目录（initialize=False）。
# 函数用途: 为跨用户审计构造某个 owner 的只读宿主。
def _owner_host(agent: object, home: object) -> SimpleNamespace:
    from ..gateway_parts.owner_conversation_store import owner_conversation_store

    return SimpleNamespace(home_paths=home, config=agent.config, capability_router=getattr(agent, "capability_router", None),
                           conversation_store=owner_conversation_store(agent, home, initialize=False))


# LLM: 设置读取失败只记结构化原因（设置忙或配置不可读），不影响用量统计。points 取 owner 决策结果日志的按点位汇总，
#   是判断某接入点是否被调用、被冷却/期限挡住的唯一来源；用量账只按用途汇总，不能拿它推断单个点位。
#   请求根本没发出去的失败类结果不进 points，单列在 points.not_sent；用量的 jev_failures/not_sent_calls 与 TUI 统计行同一口径。
#   两种“未发出”范围不同：用量的 not_sent_calls 只含建了调用记录却没有 HTTP 尝试的，points.not_sent 还含没建调用记录的冷却、
#   budget_exhausted 等，通常更大；工具说明已写明不要对比或相加。
#   scope=current_thread 时 points 与用量、观察一样只统计可信的当前会话（不含其它会话与后台点位）。
#   point_diagnostics 取 decision_reach_counts：每个点位是否开启、检查几次、调用几次、没调用的原因（原因码 + 大白话）与适用范围说明 note；
#   它按 owner 统计（diagnostics_scope=owner），不随 current_thread 缩小。
#   result_category 是结构化结果类别（selected / non_selection:* / dropped:*），两个展示面共用
#   decision_outcome_log.result_category_label 翻译成大白话；旧记录没有字段时显示“未记录”，不按状态猜。
#   逐点位的类别计数取 decision_outcome_summary 的 result_categories_by_point（同时间窗全部行、含 dropped 补充行），
#   与 TUI 决策菜单共用这一处，审计不再自己按 recent 行补标签；它属于点位诊断，同样按 owner 统计（见 _owner_point_categories）。
# 函数用途: 汇总一个 owner 的决策设置、管理员控制、时间窗内的调用统计、各接入点的决策结果与未触发原因。
def _decision_owner_report(owner_id: str, host: object, thread_ids: list[str], query: AuditQuery) -> dict:
    from ..conversation.decision_audit import decision_settings_summary, decision_usage_summary
    from ..conversation.decision_outcome_log import decision_outcome_summary
    from ..conversation.decision_reach_counts import (
        decision_point_diagnostics,
        decision_reach_summary,
    )
    from ..settings.decision_settings_schema import POINTS
    from ..user_space.owner_admin_controls import read_owner_admin_controls

    try:
        settings = decision_settings_summary(host, query.thread_id)
    except BlockingIOError:
        settings = {"unavailable": "settings_busy"}
    except Exception:  # noqa: BLE001 设置读不到只影响这一段，审计其余部分照常输出
        settings = {"unavailable": "settings_unreadable"}
    controls = read_owner_admin_controls(host.home_paths)
    reach = decision_reach_summary(host.home_paths, since=query.since)
    outcomes = decision_outcome_summary(host.home_paths, since=query.since,
                                        thread_ids=thread_ids if query.scope == "current_thread" else None)
    return {"owner_id": owner_id, "admin_controls": {key: controls[key] for key in ("decision_model_allowed", "audit_allowed")},
            "settings": settings, "usage": decision_usage_summary(host.conversation_store, thread_ids, since=query.since),
            "points": outcomes,
            "point_diagnostics": decision_point_diagnostics(POINTS, settings.get("points"), reach,
                                                            _owner_point_categories(host, query, outcomes)),
            "diagnostics_scope": "owner", "diagnostics_coverage_since": reach.get("coverage_since")}


# LLM: 点位诊断按 owner 统计（diagnostics_scope=owner，与 reach 计数同口径），不随 current_thread 缩小：
#   current_thread 时 points 已按会话过滤，这里另读一份 owner 范围的逐点类别；其它范围直接复用同一份汇总，不多读文件。只读。
# 函数用途: 取点位诊断用的逐点位结果类别计数（owner 范围）。
def _owner_point_categories(host: object, query: AuditQuery, outcomes: dict) -> dict:
    from ..conversation.decision_outcome_log import decision_outcome_summary

    if query.scope != "current_thread":
        return outcomes.get("result_categories_by_point") or {}
    owner_wide = decision_outcome_summary(host.home_paths, since=query.since, thread_ids=None)
    return owner_wide.get("result_categories_by_point") or {}


# LLM: 请求记录只经宿主写入器读取（Gateway 运行时才有），读取器不存在即报告不可用，不改从日志或配置推导队列位置。
# 函数用途: 读取这些会话在 Gateway 请求记录里的决策观察。
def _observations(agent: object, thread_owners: dict[str, str], query: AuditQuery) -> dict:
    writer = getattr(getattr(agent, "_current_run_params", None), "conversation_task_binding_callback", None)
    reader = getattr(writer, "decision_audit_observations", None)
    if not callable(reader):
        return {"available": False, "reason": "no_gateway_request_context"}
    try:
        return reader(thread_owners=thread_owners, since=query.since, limit=query.limit)
    except OSError:
        return {"available": False, "reason": "request_records_unreadable"}


# LLM: current_thread/owner 只看当前 owner；all_owners 由调用方先完成管理员许可检查。owner 编号取宿主 home 的规范编号。
# 函数用途: 按范围收集决策审计：每个 owner 的设置与用量，以及全部相关会话的观察记录。
def _decision_topic(agent: object, query: AuditQuery) -> dict:
    from ..user_space.owner_admin_controls import list_owner_home_paths

    home = agent.home_paths
    if query.scope == "all_owners":
        homes, truncated = list_owner_home_paths(home, limit=_MAX_OWNERS_COUNT)
        targets = [(owner_id, _owner_host(agent, owner_home)) for owner_id, owner_home in homes]
    else:
        truncated, targets = False, [(str(home.owner_id or "local/main"), agent)]
    owners, stores, unreadable_threads = [], {}, 0
    for owner_id, host in targets:
        if query.scope == "current_thread":
            ids = [query.thread_id]
            thread_owners = {query.thread_id: owner_id}
        else:
            store = host.conversation_store
            candidates = store.model_usage.audit_thread_ids(since=query.since)
            ids, errors, available = store.threads.audit_candidates(candidates)
            unreadable_threads += errors
            if available:
                stores[owner_id] = store.threads
        owners.append(_decision_owner_report(owner_id, host, ids, query))
    if query.scope != "current_thread":
        thread_owners = _ObservationOwners(stores)
    return {"field_glossary": dict(_DECISION_FIELD_GLOSSARY),
            "owners": owners, "owners_truncated": truncated, "unreadable_thread_records": unreadable_threads,
            "observations": _observations(agent, thread_owners, query),
            "sources": ["decision_settings", "model_usage_ledger", "decision_outcome_log", "decision_reach_counts",
                        "gateway_request_records"]}


# LLM: requests 主题实现在 audit_requests_topic（延迟导入避免循环）；范围与许可已由 execute 裁决。
# 函数用途: 收集 Gateway 请求结果（成败、错误码与处理建议、渠道、归属 owner）。
def _requests_topic(agent: object, query: AuditQuery) -> dict:
    from .audit_requests_topic import requests_topic

    return {"field_glossary": dict(_REQUEST_FIELD_GLOSSARY),
            **requests_topic(agent, query, max_owners=_MAX_OWNERS_COUNT)}


def _lifecycle_topic(agent, query):
    from .audit_lifecycle_topic import lifecycle_topic
    return lifecycle_topic(agent, query)


def _tool_calls_topic(agent, query):
    from .audit_tool_calls_topic import tool_calls_topic
    return tool_calls_topic(agent, query)


_TOPIC_COLLECTORS = {"decision": _decision_topic, "requests": _requests_topic,
                     "message_lifecycle": _lifecycle_topic, "tool_calls": _tool_calls_topic}


# LLM: 只做结构校验，越界不夹取；非法参数按 TOOL_INVALID_ARGUMENTS 返回，不读任何记录。
# 函数用途: 解析 topic/scope/since_hours/limit，返回规范值或参数错误回执。
def _parse(params: dict) -> tuple | ToolHandlerOutcome:
    topic, scope = params.get("topic"), params.get("scope", "owner")
    hours, limit = params.get("since_hours", _DEFAULT_HOURS), params.get("limit", _DEFAULT_LIMIT)
    valid = (topic in _TOPICS and scope in _SCOPES
             and type(hours) in (int, float) and 0 < hours <= _MAX_HOURS
             and type(limit) is int and 1 <= limit <= _MAX_LIMIT)
    if not valid:
        return _refuse("invalid_arguments", f"topic 须为 {'/'.join(_TOPICS)}，scope 须为 {'/'.join(_SCOPES)}，"
                                            f"since_hours 为 (0, {_MAX_HOURS}]，limit 为 1 到 {_MAX_LIMIT}。", "TOOL_INVALID_ARGUMENTS")
    import math
    if not math.isfinite(hours):
        return _refuse("invalid_arguments", "since_hours 必须是有限数字。", "TOOL_INVALID_ARGUMENTS")
    fields = ("request_id", "error_code", "channel", "until", "cursor", "message_ref", "request_ref", "tool_name", "status", "min_duration_ms")
    extra = {key: params[key] for key in fields if key in params}
    allowed = {"decision": set(), "requests": {"request_id", "error_code", "channel", "until", "cursor", "status"},
               "message_lifecycle": {"request_id", "message_ref", "request_ref"},
               "tool_calls": {"tool_name", "status", "error_code", "min_duration_ms", "until", "cursor"}}[topic]
    if set(extra) - allowed:
        return _refuse("invalid_arguments", "当前 topic 不支持字段：" + ",".join(sorted(set(extra)-allowed)), "TOOL_INVALID_ARGUMENTS")
    if topic == "message_lifecycle" and sum(bool(extra.get(key)) for key in ("request_id", "message_ref", "request_ref")) != 1:
        return _refuse("invalid_arguments", "message_lifecycle 须且只能提供一个 request_id/message_ref/request_ref。", "TOOL_INVALID_ARGUMENTS")
    since = time.time() - float(hours) * 3600
    if topic in ("requests", "message_lifecycle") and any(extra.get(key) for key in ("request_id", "message_ref", "request_ref")) and "since_hours" not in params:
        since = 0
    if extra.get("cursor"):
        try:
            state = _cursor_window(extra["cursor"])
            if state is not None:
                original_hours = state.get("since_hours")
                if original_hours is not None:
                    if type(original_hours) not in (int, float) or not 0 < original_hours <= _MAX_HOURS or not math.isfinite(original_hours):
                        raise ValueError("invalid cursor since_hours")
                    if "since_hours" in params and float(hours) != original_hours:
                        return _refuse("cursor_window_mismatch",
                            f"since_hours 实际为 {hours}，游标原窗口为 {original_hours}；本次未读取记录。"
                            "续页请省略或重复原 since_hours；要换窗口请清空 cursor 后重新查询。", "TOOL_INVALID_ARGUMENTS")
                    hours = float(original_hours)
                elif "since_hours" in params:
                    return _refuse("cursor_window_unknown",
                        "旧 cursor 未记录原 since_hours，不能猜测是否与当前值一致；本次未读取记录。"
                        "续页请省略 since_hours 并保留原 cursor/其它筛选；要换窗口请清空 cursor。", "TOOL_INVALID_ARGUMENTS")
                since = state["since"]
                original_until = state.get("until")
                if "until" in params and params["until"] != original_until:
                    return _refuse("cursor_window_mismatch",
                        f"until 实际为 {params['until']}，游标原值为 {original_until}；本次未读取记录。"
                        "续页请省略或保留原 until；要换窗口请清空 cursor。", "TOOL_INVALID_ARGUMENTS")
                extra["until"] = original_until
        except (ValueError, KeyError, TypeError):
            return _refuse("invalid_cursor", "cursor 无效；清空 cursor 并重新查询。", "TOOL_INVALID_ARGUMENTS")
    try:
        from ..gateway_parts.request_audit_records import OutcomeQuery, _validate_query
        _validate_query(OutcomeQuery(frozenset(), {}, "", since, limit, **extra))
    except (ValueError, TypeError) as error:
        return _refuse("invalid_arguments", str(error), "TOOL_INVALID_ARGUMENTS")
    return topic, scope, float(hours), limit, since, extra


def _cursor_window(cursor: str) -> dict | None:
    """公开游标只承载原窗口描述；权限和source/filter绑定仍由原读取器核验。"""
    import base64

    if not cursor.startswith(("h:", "q:", "h0:", "t:")):
        return None
    state = json.loads(base64.urlsafe_b64decode(cursor.split(":", 1)[1]))
    if not isinstance(state, dict):
        raise ValueError("invalid cursor window state")
    return state


def _bind_cursor_window(result: dict, topic: str, hours: float | None) -> None:
    """下一页保存首查相对时长，重传相同小时数仍使用原绝对起点；旧游标不补猜测值。"""
    import base64

    page = result.get(topic)
    if not isinstance(page, dict) or hours is None:
        return
    cursor = page.get("next_cursor")
    if not isinstance(cursor, str) or not cursor:
        return
    state = _cursor_window(cursor)
    if state is not None:
        state["since_hours"] = hours
        page["next_cursor"] = cursor.split(":", 1)[0] + ":" + base64.urlsafe_b64encode(json.dumps(state).encode()).decode()


# LLM: 拒绝都在读记录之前（not_started），带稳定原因码；权限类用 AUDIT_ACCESS_DENIED。
# 函数用途: 生成统一的拒绝回执。
def _refuse(reason: str, message: str, code: str, *, next_action: str = "") -> ToolHandlerOutcome:
    return ToolHandlerOutcome(TOOL_NAME, False, json.dumps({"reason": reason, "message": message}, ensure_ascii=False),
                              error_code=code, effect_outcome="not_started", next_action=next_action,
                              result_envelope={TOOL_NAME: {"reason": reason}})


# LLM: 与 core 注册条件配套（main_agent/user owner 注册，子代理隐藏）；只读，不需审批，可并行。
# 类用途: 按主题与范围读取权威结构化记录，输出可核对的审计结果。
class AuditRecordsTool(BaseTool):
    model_spec = ToolModelSpec(
        name=TOOL_NAME,
        description=(
            "主会话只读审计。报错或没回复用 requests 查请求，message_lifecycle 查消息链，decision 查决策。"
            "查工具耗时和错误的 tool_calls 仅支持scope=owner。用量看 usage，未覆盖不能判零次或失败。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "topic": {"type": "string", "enum": list(_TOPICS),
                          "description": "message_lifecycle 须从 request_id、message_ref、request_ref 中选一项"},
                "scope": {"type": "string", "enum": list(_SCOPES),
                          "description": "默认本人，current_thread 限本会话，tool_calls仅支持owner，all_owners 须跨用户审计许可"},
                "since_hours": {"type": "number", "exclusiveMinimum": 0, "maximum": _MAX_HOURS,
                                "description": f"默认近 {_DEFAULT_HOURS} 小时，按请求或引用精查不限，续页可省略"},
                "request_id": {"type": "string", "description": "请求或消息链的准确请求号"},
                "error_code": {"type": "string", "description": "请求或工具的错误码"},
                "channel": {"type": "string", "description": "仅 requests 渠道"},
                "cursor": {"type": "string", "description": "仅requests/tool_calls 沿用 next_cursor 和筛选，换窗口或来源换代须清空"},
                "message_ref": {"type": "string", "description": "消息短引用"},
                "request_ref": {"type": "string", "description": "请求短引用"},
                "tool_name": {"type": "string", "description": "仅tool_calls且scope=owner，填准确工具名"},
                "status": {"type": "string", "description": "请求或工具的协议状态，区别于错误码"},
                "until": {"type": "number", "minimum": 0, "description": "请求或工具的结束时间，Unix 秒"},
                "min_duration_ms": {"type": "number", "minimum": 0, "description": "工具最短耗时，毫秒"},
                "limit": {"type": "integer", "minimum": 1, "maximum": _MAX_LIMIT,
                          "description": f"默认 {_DEFAULT_LIMIT} 条"},
            },
            "required": ["topic"],
            "additionalProperties": False,
        },
        hints=ToolModelHints(category="system", use_cases=(
            "用户问决策模型/Jev 今天有没有被调用、成功几次、失败原因",
            "用户问决策花了多少 token、哪些会话调用最多",
            "排查决策设置是否生效（总开关、各点模式、等待时间）",
            "用户说在飞书/IM/TUI 发消息报错或没回复：topic=requests 查错误码与处理建议（别的用户的请求要 scope=all_owners）",
        ), avoid_when=("需要修改设置时（用 user_config）",)),
    )
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("read_only"),
        sandbox_policy=SandboxPolicy("none"),
        concurrency_policy=ConcurrencyPolicy("parallel_safe"),
        resource_scopes=ResourceScopePolicy(mode="declared", static_scopes=("audit_records:current_owner",)),
        output_policy=OutputPolicy(trust="runtime"),
        promotes_task=False,
        mutates_workspace=False,
    )

    # 函数用途: 保存宿主 agent，身份与会话在执行时从它读取。
    def __init__(self, agent: object) -> None:
        self._agent = agent

    # LLM: 审计按主会话 owner 身份读取，子代理运行里隐藏，避免下级代理代表 owner 读全部会话。
    # 函数用途: 子代理运行中报告本工具不可用。
    def availability(self) -> ToolAvailability:
        if current_subagent_run_id(self._agent):
            return ToolAvailability.unavailable("仅主会话可读取审计，请交由主会话查询。")
        return ToolAvailability.ready()

    # LLM: 先校验参数，再按 owner 控制与管理员许可裁决范围，最后才读记录；只读，没有副作用。
    # 函数用途: 执行一次审计查询并返回 JSON 结果。
    def execute(self, params: dict) -> ToolHandlerOutcome:
        from ..user_space.owner_admin_controls import (
            cross_owner_audit_allowed,
            read_owner_admin_controls,
        )

        parsed = _parse(params)
        if isinstance(parsed, ToolHandlerOutcome):
            return parsed
        if current_subagent_run_id(self._agent):
            return _refuse("subagent_not_allowed", "仅主会话可读取审计；请由主会话调用。", "AUDIT_ACCESS_DENIED")
        topic, scope, hours, limit, since, extra = parsed
        home = getattr(self._agent, "home_paths", None)
        controls = read_owner_admin_controls(home)
        if not controls["audit_allowed"]:
            if controls["source"] == "unreadable":
                return _refuse("policy_unreadable", "审计策略无法读取，未查询记录。", "AUDIT_ACCESS_DENIED",
                               next_action="请管理员核对本用户的审计策略，恢复可读后再查。")
            return _refuse("audit_disabled_by_admin", "管理员已关闭本用户审计，未查询记录。", "AUDIT_ACCESS_DENIED",
                           next_action="请管理员确认是否为本用户开启 audit_allowed。")
        if scope == "all_owners" and not cross_owner_audit_allowed(home):
            return _refuse("cross_owner_not_allowed", "跨用户审计需要管理员在 admin_controls 里明确开启。", "AUDIT_ACCESS_DENIED")
        thread_id = _trusted_thread(self._agent) if scope == "current_thread" else ""
        if scope == "current_thread" and not thread_id:
            return _refuse("no_trusted_thread", "当前运行没有可信会话；请改用 scope=owner。", "TOOL_INVALID_ARGUMENTS")
        query = AuditQuery(topic, scope, thread_id, since, limit, **extra)
        try:
            result = _TOPIC_COLLECTORS[topic](self._agent, query)
        except ValueError as error:
            return _refuse("invalid_cursor_or_selector", str(error), "TOOL_INVALID_ARGUMENTS")
        incoming_window = _cursor_window(extra["cursor"]) if extra.get("cursor") else None
        window_hours = hours if not extra.get("cursor") else incoming_window.get("since_hours") if incoming_window else None
        _bind_cursor_window(result, topic, window_hours)
        report = {"topic": topic, "scope": scope, "window": {"since_hours": window_hours, "since": round(query.since, 3)},
                  **result, "not_read": "日志与对话/记忆正文不在审计读取范围内"}
        return ToolHandlerOutcome(TOOL_NAME, True, json.dumps(report, ensure_ascii=False))


__all__ = ["AuditRecordsTool", "TOOL_NAME"]
