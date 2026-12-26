# LLM: 工具只调已登记的只读投影，不刷新服务；游标用公共来源+范围指纹校验，不另造签名或分页状态。
# 模块用途: 以短总览、分块分页和精确条目回答自身问题；能力族沿原快照投影，不另建静态能力表。
from __future__ import annotations

import base64
import hashlib
import json
from collections import Counter
from dataclasses import dataclass, replace
from typing import Any

from ..contracts.tool_input_schema import validate_tool_input
from ..settings.defaults import default_config_int
from .models import (
    BaseTool,
    ConcurrencyPolicy,
    EffectResolverPolicy,
    ToolHandlerOutcome,
    ToolInvocationContext,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
    tool_effect_for_runtime_policy,
)
from .self_map_display import (
    compact_columns,
    compact_item,
    compact_metadata,
    coverage_summary,
    status_summary,
)
from .self_map_registry import (
    SectionDescriptor,
    SectionProjection,
    SelfMapReadContext,
    SelfMapRegistry,
    SelfMapSectionUnknown,
    next_read,
    unknown_observation_notice,
)

# 常见目录最多60条；只改变紧凑目录条数，不调大原输出归档阈值。
SELF_MAP_PAGE_DEFAULT_COUNT = 60
# 默认 JSON 页字符上限，同时服从原预览字符/外置字节阈值；不是提高归档上限。
SELF_MAP_PAGE_DEFAULT_MAX_CHARS = 3500


# LLM: 来源指纹变化不是参数坏，而是旧页不可续接；固定码避免泄露路径或错误正文。
# 类用途: 区分目录过期与普通参数错误。
class SelfMapCursorStale(ValueError):
    pass


# LLM: 预算小于最小结构时明确报错，不能截断 JSON、伪称空页或制造原地续读循环。
# 类用途: 区分输出预算不足与错误查询参数。
class SelfMapResponseTooLarge(ValueError):
    pass


# 分块可用原领域计数和位置取一页；其它来源仍参与每次游标校验。
@dataclass(frozen=True, kw_only=True)
class IndexedSection(SectionDescriptor):
    page_reader: Any


@dataclass(frozen=True, kw_only=True)
class IndexedProjection(SectionProjection):
    inventory_size: int
    snapshot: tuple
    positions: dict[str, int]
    after_key: str


class _QueryError(ValueError):
    """只公开本工具定义的参数提示，避免回显目录来源抛出的异常。"""

    def __init__(self, reason: str, next_action: str):
        super().__init__(reason)
        self.next_action = next_action


# LLM: provider 由 composition root 注入；handler 不保存库存、原始对象或 loaded，每调用只做临时投影。
# 类用途: 为主会话提供常驻的统一自我目录入口。
class SelfMapTool(BaseTool):
    _base_spec = ToolModelSpec(
        name="self_map", description="只读本人能力、目录、权限、模型和工作状态。无参总览，按 section 查详情，目录不授予权限。",
        input_schema={"type": "object", "properties": {
            "section": {
                "type": "string",
                "description": "分块编号。",
            },
            "item": {
                "type": "string",
                "description": "分块内的精确 ID，与翻页参数互斥。",
            },
            "cursor": {
                "type": "string",
                "description": "同一分块用 next_cursor。",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 100,
                "description": "指定条数看详细页，省略看紧凑列表。",
            },
        }, "additionalProperties": False},
        hints=ToolModelHints(
            category="introspection",
            use_cases=(
                "先无参数查看当前代理已挂载的工具族、Skill、模型档位、权限与工作区总览",
                "按 section 与 cursor/item 分页或精读某个能力分块的公开目录元数据",
            ),
            avoid_when=(
                "需要检索或读取某个 Skill 的 SKILL.md 完整步骤正文时改用 skill_search",
                "需要查看当前任务下级子代理实时运行树与报告引用时改用 list_agents",
                "需要新增或修改长期记忆、人格设定或运行配置时改用 remember、update_persona 或 user_config（self_map 仅只读）",
            ),
            keywords=("自己", "装了什么", "权限", "目录", "能力清单", "self_map"),
            examples=(
                "{}",
                '{"section":"tools"}',
                '{"section":"tools","limit":20}',
            ),
        ),
    )
    runtime_policy = ToolRuntimePolicy(effect_resolver=EffectResolverPolicy("read_only"), concurrency_policy=ConcurrencyPolicy("parallel_safe"))

    # LLM: 构造只保存依赖，领域读者在各自装配点登记，不在工具维护固定领域列表。
    # 函数用途: 接入原 Agent 与声明注册表。
    def __init__(self, agent: Any, sections: SelfMapRegistry):
        self.agent = agent
        self.sections = sections

    # LLM: 只读取装配期声明；每次返回独立schema，不缓存库存、身份、时间或路径，新增登记也同源更新枚举。
    # 函数用途: 让模型第一次调用前看见全部合法编号与静态用途，不执行reader。
    @property
    def model_spec(self):
        return _registered_spec(self._base_spec, self.sections)

    # LLM: 兼容本地调用也复用原 registry 快照；生产执行必须优先 execute_scoped。
    # 函数用途: 在当前默认范围读取一次目录。
    def execute(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        return self.execute_scoped(params, ToolInvocationContext(self.agent.tools.runtime_snapshot()))

    # LLM: 先校验再读权威；错编号只列声明、不执行读源，预算不足不伪称空库；不回显异常正文。
    # 函数用途: 在授权面内返回目录，给错编号和过期游标合法恢复入口。
    def execute_scoped(self, params: dict[str, Any], context: ToolInvocationContext) -> ToolHandlerOutcome:
        from contextlib import nullcontext

        from ..user_space import kept_files

        owner_home_dir = self.agent.home_paths.owner_home_dir if self.agent.home_paths is not None else None
        probe_scope = (
            kept_files.readonly_probe_scope(owner_home_dir, scope="user")
            if owner_home_dir is not None
            else nullcontext()
        )
        try:
            _validate_query(params, self.sections)
            with probe_scope:
                read_context = SelfMapReadContext.for_call(self.agent, context)
                payload = self._query(params, read_context)
        except SelfMapSectionUnknown:
            return _outcome(False, {"error": "section 编号无效，请先不带参数看总览。",
                            "valid_sections": [row.id for row in self.sections.descriptors()],
                            "next_read": next_read("self_map", {})}, "TOOL_INVALID_ARGUMENTS")
        except SelfMapResponseTooLarge:
            return _outcome(False, {"error": "当前输出预算无法容纳最小目录回执，请调整预览预算或查询精确条目。"}, "SELF_MAP_RESPONSE_TOO_LARGE")
        except SelfMapCursorStale:
            return _outcome(False, {"error": "来源快照已变化，请重读本分块。", "next_read": next_read("self_map", {"section": params["section"]})}, "SELF_MAP_CURSOR_STALE")
        except _QueryError as exc:
            return _outcome(False, {"error": str(exc)}, "TOOL_INVALID_ARGUMENTS", next_action=exc.next_action)
        except ValueError:
            return _outcome(False, {"error": "无法解析当前目录投影。"}, "TOOL_INVALID_ARGUMENTS",
                            next_action="请无参重读总览，再按返回的 next_read 查询。")
        return _outcome(True, payload)

    # LLM: 总览只读overview声明，专项按完整登记寻址；保留真实归档预算、原分页和详情权限，不复制编号枚举。
    # 函数用途: 分派总览、分页和详情；能力族从同次原领域投影聚合，不额外读取或刷新快照。
    def _query(self, params: dict[str, Any], context: SelfMapReadContext) -> dict[str, Any]:
        section = params.get("section")
        if not section:
            projections = [(descriptor, _read_projection(descriptor, context, summary=True)) for descriptor in self.sections.overview_descriptors()]
            payload = {"sections": [_overview(descriptor, projection) for descriptor, projection in projections],
                       "capability_families": {descriptor.id: _capability_families(projection)
                           for descriptor, projection in projections if descriptor.id in {"tools", "skills"}}}
            if not _fits_default(payload, context):
                raise SelfMapResponseTooLarge()
            return payload
        descriptor = self.sections.get(section)
        projection = _read_projection(descriptor, context, item=params.get("item"), page=params)
        if params.get("item"):
            item = next((row for row in projection.items if row["id"] == params["item"]), None)
            if item is None:
                raise _QueryError("当前分块未找到该 item。", "去掉 item 重读分块，复制列表中的精确编号。")
            return {"section": section, "item": _item_entry(item, section, context, detail=True), "detail_complete": True,
                    "completeness": projection.completeness, "source": projection.source, "errors": projection.errors,
                    **_summary(projection, "total"), "locations": projection.locations,
                    **_family_fields(section, projection)}
        return _page(params, context, projection)


# LLM: 不允许查询时偷带身份或服务回调；bool 不是整数，只有分块列表支持分页。
# 函数用途: 在来源读取前拒绝错误参数组合。
def _validate_query(params: dict[str, Any], registry: SelfMapRegistry) -> None:
    if set(params) - {"section", "item", "cursor", "limit"}:
        raise _QueryError("含未声明的参数。", "仅保留 section、item、cursor、limit 中需要的字段。")
    for field in ("section", "item", "cursor"):
        if field in params and (type(params[field]) is not str or not params[field].strip()):
            raise _QueryError(f"{field} 必须是非空字符串。", f"请复制上次回执中的 {field} 或省略该字段。")
    if any(key in params for key in ("item", "cursor", "limit")) and "section" not in params:
        raise _QueryError("缺少 section。", "请无参查总览，再带分块编号 section 查询。")
    if "item" in params and any(key in params for key in ("cursor", "limit")):
        raise _QueryError("按 item 查单项不能翻页。", "仅传 section 和 item，去掉 cursor、limit。")
    if "limit" in params and (type(params["limit"]) is not int or not 1 <= params["limit"] <= 100):
        raise _QueryError("limit 超出范围或类型错误。", "请填 1–100 的整数或省略 limit。")
    if "section" in params:
        registry.get(params["section"])
    if "cursor" in params:
        _decode_cursor(params["cursor"])


# LLM: 读源失败只报安全码；显示标题和列表形态来自声明，不从领域ID或自由文本决定行为。
# 函数用途: 取得一个领域的公共快照，区分不可用与完整空集。
def _read_projection(descriptor: Any, context: SelfMapReadContext, *, summary=False, item=None, page=None) -> SectionProjection:
    try:
        if page and isinstance(descriptor, IndexedSection):
            cursor = _decode_cursor(page["cursor"]) if "cursor" in page else {}
            projection = descriptor.page_reader(context, item=item, after=_indexed_position(cursor),
                                                limit=page.get("limit", SELF_MAP_PAGE_DEFAULT_COUNT))
        elif item and descriptor.item_reader is not None:
            projection = descriptor.item_reader(context, item)
            if projection is None:
                return SectionProjection((), "partial", count_known=False)
        elif summary and descriptor.summary_reader is not None:
            projection = descriptor.summary_reader(context)
            projection = replace(projection, count_known=projection.count_known and projection.summary_count is not None)
        else:
            projection = descriptor.reader(context)
        return replace(projection, title=descriptor.title, list_mode=descriptor.list_mode)
    except (OSError, RuntimeError, TypeError, AttributeError, ValueError):
        return SectionProjection((), "partial", "unavailable", ("SELF_MAP_SOURCE_UNAVAILABLE",), count_known=False,
                                 title=descriptor.title, list_mode=descriptor.list_mode)


# LLM: 总览不带路径或库存清单；标题已在状态句里，不重复字段挤占原预算；未知数量仍保留原因及null。
# 函数用途: 给每域一行数量、空状态和查询入口，不重复同一标题。
def _overview(descriptor: Any, projection: SectionProjection) -> dict[str, Any]:
    return {"section": descriptor.id, **_summary(projection, "count"),
            "summary": _overview_status(projection),
            "state": _projection_state(projection),
            "completeness": projection.completeness, "next_read": next_read("self_map", {"section": descriptor.id})}


# LLM: 完整性与 count_known 必须同时成立；没有计数接口的空投影也不能声称已知 empty。
# 函数用途: 总览与列表同源区分完整空集和未统计。
def _projection_state(projection: SectionProjection) -> str:
    empty = _projection_count(projection) == 0 and projection.state == "known"
    return "empty" if empty else projection.state


# LLM: 已展开目标直接读；授权但收起的目标先发现并保留精确后续参数，无资格或可能写入的目标才回地图。
# 函数用途: 补合法读建议，避免收起的合法查询在地图详情之间空转。
def _item_entry(item: dict[str, Any], section: str, context: SelfMapReadContext, *, detail: bool = False) -> dict[str, Any]:
    row = dict(item)
    candidate = row.get("next_read") or {}
    if _readable_entry(candidate, context):
        return row
    if _readable_entry(candidate, context, expanded=False) and "tool_search" in context.visible_names:
        row["next_read"] = next_read("tool_search", {"query": candidate["tool"], "limit": 1})
        row["after_expansion"] = candidate
        return row
    row["next_read"] = next_read("self_map", {"section": section} if detail else {"section": section, "item": row["id"]})
    return row


# LLM: 先拒绝坏结构，再用冻结定义和原effect判定；发现后读口仍不能放宽工具授权或schema。
# 函数用途: 受控拒绝结构错误、不存在、未展开或可能写入的读建议。
def _readable_entry(candidate: Any, context: SelfMapReadContext, *, expanded: bool = True) -> bool:
    if not isinstance(candidate, dict):
        return False
    tool = candidate.get("tool")
    if type(tool) is not str or not tool.strip() or not isinstance(candidate.get("arguments"), dict):
        return False
    if expanded and tool not in context.visible_names:
        return False
    runtime = context.snapshot.runtime(tool)
    if runtime is None or not validate_tool_input(candidate["arguments"], runtime.model_spec.input_schema).ok:
        return False
    return tool_effect_for_runtime_policy(runtime.runtime_policy, candidate["arguments"]) == "read_only"


# LLM: 指纹绑定公共条目、数量、位置及显示声明；摘要/列形态变化也拒旧游标，不含秘密或秘密散列。
# 函数用途: 计算公共来源与范围指纹，业务数量、访问状态或显示合同改变也拒旧游标。
def _fingerprint(context: SelfMapReadContext, params: dict[str, Any], projection: SectionProjection) -> str:
    scope = (str(getattr(context.agent.home_paths, "owner_home_dir", "")), context.snapshot.snapshot_hash, context.thread_id,
             context.child, context.context_scope, sorted(context.visible_names), params["section"])
    inventory = projection.snapshot if isinstance(projection, IndexedProjection) else projection.items
    fields = [scope, inventory, projection.completeness, projection.errors,
              projection.source, projection.state, projection.count_known,
              projection.counts, projection.count_reasons, projection.locations, projection.count_reason,
              projection.summary, projection.count_labels, projection.title, projection.list_mode,
              projection.summary_count, projection.summary_families]
    payload = json.dumps(fields, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


# LLM: 游标结构严格校验，不用 eval 或签名；来源不匹配是 stale，任意偏移不能扩大授权。
# 函数用途: 解码偏移及公共来源指纹。
def _decode_cursor(cursor: str) -> dict[str, Any]:
    try:
        value = json.loads(base64.b64decode(cursor.encode(), altchars=b"-_", validate=True))
    except (ValueError, UnicodeError):
        value = None
    if (not isinstance(value, dict) or set(value) != {"offset", "fingerprint"}
            or type(value["offset"]) is not int or value["offset"] < 0 or type(value["fingerprint"]) is not str):
        raise _QueryError("cursor 格式无效。", "原样传同一分块的 next_cursor，或省略 cursor 从首页重查。")
    return value


# 函数用途: 保持原指纹长度和压页预算，完整摘要用 Base64，余下二十位存原库行号。
def _indexed_fingerprint(version, offset, position, key):
    payload = json.dumps((version, offset, position, key), ensure_ascii=False).encode()
    return base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).decode() + f"{position:020d}"


# 函数用途: 位置仅供定位，原始编号与作用域、偏移和目录代次一起复核。
def _indexed_position(cursor):
    token = cursor.get("fingerprint", "")
    if len(token) == 64 and token[44:].isascii() and token[44:].isdigit():
        position = int(token[44:])
        if position < 1 << 63:
            return position
    return 0


# LLM: 默认列表先压成列式短行再按真实预算收页；完整性状态列不得丢失，状态卡/显式limit保留公开详情，ID和名称不截。
# 函数用途: 常见目录一次列全并给逐条详情参数，预算不足仍有精确续页，不改变归档规则。
def _page(params: dict[str, Any], context: SelfMapReadContext, projection: SectionProjection) -> dict[str, Any]:
    items = sorted(projection.items, key=lambda row: row["id"])
    fingerprint = _fingerprint(context, params, projection)
    cursor = _decode_cursor(params["cursor"]) if params.get("cursor") else {"offset": 0, "fingerprint": fingerprint}
    offset, limit = cursor["offset"], params.get("limit", SELF_MAP_PAGE_DEFAULT_COUNT)
    indexed = isinstance(projection, IndexedProjection)
    expected = (_indexed_fingerprint(fingerprint, offset, _indexed_position(cursor), projection.after_key)
                if indexed and params.get("cursor") else fingerprint)
    if cursor["fingerprint"] != expected:
        raise SelfMapCursorStale()
    size = projection.inventory_size if indexed else len(items)
    if offset > size:
        raise _QueryError("cursor 已超过当前列表末尾。", "省略 cursor 重查该分块，按新的 next_cursor 翻页。")
    compact = "limit" not in params and projection.list_mode
    columns = compact_columns(items)
    if any('integrity_state' in row for row in items):
        columns.append('integrity_state')
    if indexed and projection.after_key:
        rows = [row for row in items if row["id"] > projection.after_key][:limit]
    else:
        rows = items[offset:offset + limit]
    selection = {"items": [compact_item(row, columns) if compact else _item_entry(row, params["section"], context)
                            for row in rows],
                 "keys": [row["id"] for row in rows], "size": size,
                 "offset": offset, "fingerprint": fingerprint, "compact": compact,
                 "display": compact_metadata(params["section"], columns, items) if compact else {}}
    payload = _page_result(params, projection, selection)
    while "limit" not in params and not _fits_default(payload, context):
        _shrink_default_selection(selection, params["section"])
        payload = _page_result(params, projection, selection)
    return payload


# LLM: 只改临时页片；列式行已经是短摘要，不能再截身份或名称；旧状态卡仍最多缩一次。
# 函数用途: 单层收紧默认页，保留原身份、详情恢复入口和失败条件。
def _shrink_default_selection(selection, section):
    rows = selection["items"]
    if len(rows) > 1:
        rows.pop()
        return
    if selection.get("compact"):
        raise SelfMapResponseTooLarge()
    if rows and rows[0].get("detail_complete") is not False:
        rows[0] = _brief_item(rows[0], section)
        return
    raise SelfMapResponseTooLarge()


# LLM: 总览/分块数量与未观测说明同源；null不被0覆盖，领域计数原因不被通用状态说明替换。
# 函数用途: 生成公共数量摘要、逐项未知原因和投影级未观测说明。
def _summary(projection: SectionProjection, count_key: str) -> dict[str, Any]:
    count = _projection_count(projection)
    known = count is not None
    reason = projection.count_reason or ("来源不完整或没有无副作用的完整计数接口。" if not known else "")
    return {count_key: count, "count_reason": reason,
            **unknown_observation_notice(projection.state),
            **({"counts": projection.counts} if projection.counts else {}),
            **({"count_reasons": projection.count_reasons} if projection.count_reasons else {})}


# LLM: 计数只能来自完整投影或显式证明；bool/负数不作为数量，partial永不承诺全量。
# 函数用途: 给轻量摘要和旧完整列表统一取得真实总数。
def _projection_count(projection):
    if projection.completeness != "complete" or not projection.count_known:
        return None
    count = projection.summary_count
    return len(projection.items) if count is None else count if type(count) is int and count >= 0 else None


# LLM: 原显示器按items长度计数，轻量读者不物化items；不得因此显示条目0或当前为空。
# 函数用途: summary计数存在时准确生成状态句，旧领域沿原显示器。
def _overview_status(projection):
    if projection.summary_count is None:
        return status_summary(projection)
    count = _projection_count(projection)
    parts = ["条目" + (str(count) if count is not None else "未统计")]
    parts.extend(projection.count_labels.get(key, key) + (str(value) if value is not None else "未统计")
                 for key, value in projection.counts.items())
    state = "当前为空" if _projection_state(projection) == "empty" else projection.state
    return projection.title + "：" + "、".join(parts) + "；" + state + "。"


# LLM: 摘要与coverage同源给已全或实际剩余；共享详情模板绑定每行item参数，不复制60份调用壳或扩大阈值。
# 函数用途: 返回目录页及全投影类别计数，不把分页条数当能力总数，不保存分页状态。
def _page_result(params, projection, selection):
    tail = selection["offset"] + len(selection["items"])
    remaining = selection["size"] - tail
    cursor = {"offset": tail, "fingerprint": selection["fingerprint"]}
    if remaining and isinstance(projection, IndexedProjection):
        key = selection["keys"][len(selection["items"]) - 1]
        position = projection.positions.get(key, 0)
        cursor["fingerprint"] = _indexed_fingerprint(selection["fingerprint"], tail, position, key if position else "")
    following = base64.urlsafe_b64encode(json.dumps(cursor, separators=(",", ":")).encode()).decode() if remaining else None
    # 原展示器以本地数组长度减去位置，分页投影只给它等价的剩余数。
    coverage = coverage_summary(projection, len(projection.items) - remaining)
    arguments = {"section": params["section"], "cursor": following, **({"limit": params["limit"]} if "limit" in params else {})}
    return {"section": params["section"], "items": selection["items"], **_summary(projection, "total"),
            "summary": (projection.summary or status_summary(projection)) + coverage,
            "coverage": coverage, "remaining": remaining,
            **selection["display"],
            "returned": len(selection["items"]), "completeness": projection.completeness, "state": _projection_state(projection),
            "next_cursor": following, "next_read": next_read("self_map", arguments) if following else None,
            "source": projection.source, "errors": projection.errors, "locations": projection.locations,
            **_family_fields(params["section"], projection)}


# LLM: tool_projection来自ToolRuntimeSnapshot的category/group，skill_projection来自已核owner的SkillSnapshot；不回查全集。
# 函数用途: 对完整公开投影按开放类别计数，未绑定或降级来源返回None而不是假空集。
def _capability_families(projection: SectionProjection) -> dict[str, int] | None:
    if projection.completeness != "complete" or not projection.count_known:
        return None
    if projection.summary_families is not None:
        return dict(projection.summary_families)
    if projection.summary_count is not None and not projection.items:
        return None
    categories = (str(row.get("group") or row.get("category") or "uncategorized") for row in projection.items)
    return dict(sorted(Counter(categories).items()))


# LLM: 仅现有工具/方法读域附加类别摘要；不能给其它领域猜类别或授予可调用性。
# 函数用途: 为列表和详情共用能力族字段，类别计数与原完整性说明配套。
def _family_fields(section: str, projection: SectionProjection) -> dict[str, Any]:
    return {"capability_families": _capability_families(projection)} if section in {"tools", "skills"} else {}


# LLM: 只裁过长非身份字段，明确列出遗漏并给地图详情；path/id/name不截，详情仍返回原完整公开字段。
# 函数用途: 最小单条太大时形成短卡，不以摘要冒充完整详情。
def _brief_item(item, section):
    protected = {"id", "name", "path", "state", "next_read"}
    omitted = [key for key, value in item.items() if key not in protected and len(json.dumps(value, ensure_ascii=False)) > 256]
    return {**{key: value for key, value in item.items() if key not in omitted}, "detail_fields": omitted,
            "detail_complete": False, "next_read": next_read("self_map", {"section": section, "item": item["id"]})}


# LLM: 归档真正用字符/UTF8阈值和预览字符双门；不改配置、不请求保留正文豁免，0外置仍遵从原政策。
# 函数用途: 按当前有效预览和归档上限判断默认 JSON 是否能直接进入模型。
def _fits_default(payload, context):
    config = context.agent.config
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    threshold = getattr(config, "tool_output_externalize_min_chars", default_config_int("tool_output_externalize_min_chars"))
    return len(encoded) <= _default_budget(config) and len(encoded.encode()) < threshold


# LLM: 默认页只收紧原预览预算；单独入口便于真实阈值变异，不持有运行时状态。
# 函数用途: 给默认输出一个固定安全上限并服从更小的有效预览配置。
def _default_budget(config):
    return min(SELF_MAP_PAGE_DEFAULT_MAX_CHARS, getattr(config, "tool_output_preview_chars", default_config_int("tool_output_preview_chars")))


# LLM: 只序列化原公共投影与固定错误，不回显异常/输入值。
# 函数用途: 返回工具框架的标准结果。
def _outcome(ok: bool, payload: dict[str, Any], code: str = "", *, next_action: str = "") -> ToolHandlerOutcome:
    return ToolHandlerOutcome("self_map", ok, json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                              error_code=code, effect_outcome="" if ok else "not_started", next_action=next_action)


# LLM: schema和说明仅由登记声明生成；空装配不生成非法空enum，不执行reader、不拼运行态，返回独立字典避免跨Agent污染。
# 函数用途: 从唯一登记表生成合法编号枚举和逐编号用途；空目录仍可合法查询总览。
def _registered_spec(base, registry):
    descriptors = registry.descriptors()
    selector = {
        **base.input_schema["properties"]["section"],
        **({"enum": [row.id for row in descriptors]} if descriptors else {}),
    }
    properties = base.input_schema["properties"] | {"section": selector}
    description = base.description + "紧凑行按 item_columns 和 item_defaults 读，合并 detail_next_read.arguments 查单项。"
    selector["description"] += "、".join(row.id + " " + (row.purpose or row.title) for row in descriptors)
    return replace(base, description=description, input_schema=base.input_schema | {"properties": properties}, schema_hash="")
