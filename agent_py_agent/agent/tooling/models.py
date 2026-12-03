# LLM: 本模块定义不可变工具合同；宿主展示投影不改注册身份或权限，执行权威回调只留在当前调用上下文。
# 模块用途: 统一工具声明、结果和调用上下文；self_map等发现入口只保护展示，不增加授权。
from __future__ import annotations

"""Defines stable tool metadata, retrieval hits, and base execution contracts."""

import hashlib
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ..common import hot_json
from ..common.fast_dataclass import fast_frozen, slot_setter
from ..common.log_redaction import redact_sensitive_text
from ..contracts.gates.network_safety import NetworkEgressPolicy
from ..retrieval.embedding import EmbeddingProvider, cosine
from ..retrieval.embedding_usage import counted_as, embedding_input_type
from ..workspace_read_context import WorkspaceReadContext
from ..workspace_write_context import WorkspaceWriteContext
from .input_schema import canonicalize_tool_input_schema, clone_json_value
from .versioned_input_decoder import canonical_error_contract as error_contract


class ToolFailureStage(str, Enum):
    """Stable host-observed layer for a failed tool call.

    The value is written only by the runtime boundary that owns the decision.
    Tool output text and model prose never participate in stage selection.
    """

    PROTOCOL = "protocol"
    AUTHORIZATION = "authorization"
    VALIDATION = "validation"
    RUNTIME_GATE = "runtime_gate"
    EXECUTION = "execution"
    EFFECT_RECONCILIATION = "effect_reconciliation"
    PERSISTENCE = "persistence"


_TOOL_FAILURE_STAGE_VALUES = frozenset(item.value for item in ToolFailureStage)


# LLM: 可信补参只引用当前 Registry 提供的结构化运行事实，条件也只能是工具字段的精确值匹配。
# 类用途: 声明一个缺失参数可从哪些可信路径依次取得，以及在哪个明确动作变体下允许补入。
@fast_frozen
@dataclass(frozen=True, slots=True)
class TrustedParameterBinding:
    source_refs: tuple[str, ...]
    when: tuple[tuple[str, Any], ...] = ()
    authority: str = "fill_missing"

    def __post_init__(self) -> None:
        source_refs = tuple(str(item or "").strip() for item in self.source_refs)
        if not source_refs or any(not item for item in source_refs):
            raise ValueError("trusted parameter binding requires non-empty source_refs")
        if len(set(source_refs)) != len(source_refs):
            raise ValueError("trusted parameter binding source_refs must be unique")
        conditions = tuple((str(name or "").strip(), value) for name, value in self.when)
        if any(not name for name, _value in conditions):
            raise ValueError("trusted parameter binding condition name is required")
        if len({name for name, _value in conditions}) != len(conditions):
            raise ValueError("trusted parameter binding condition names must be unique")
        authority = str(self.authority or "fill_missing").strip().lower()
        if authority not in {"fill_missing", "must_match", "host_authoritative"}:
            raise ValueError(f"invalid trusted parameter authority: {authority}")
        _set_binding_source_refs(self, source_refs)
        _set_binding_when(self, conditions)
        _set_binding_authority(self, authority)


_set_binding_source_refs = slot_setter(TrustedParameterBinding, "source_refs")
_set_binding_when = slot_setter(TrustedParameterBinding, "when")
_set_binding_authority = slot_setter(TrustedParameterBinding, "authority")


# LLM: 只影响目录展示与检索，不参与权限、snapshot_hash 或 tool_manifest（那里逐字段列出，不含新增的收起字段）。
#   default_deferred 是工具自己声明的“默认收起”：开关 tool_default_deferral_enabled 打开时由 ToolRegistry 并入结构性收起，
#   deferred_summary 是收起后留在目录索引里的一句用途，声明收起时必填。改字段要同步 registry 的收起计算与 test_tool_default_deferral。
# 类用途: 给每个工具附带目录分类、检索关键词、用法提示，以及“默认收起时目录里显示哪一句用途”。
@fast_frozen
@dataclass(frozen=True, slots=True)
class ToolModelHints:
    """Soft catalog and retrieval hints; never an authorization input."""

    category: str = "general"
    use_cases: tuple[str, ...] = ()
    avoid_when: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    examples: tuple[str, ...] = ()
    # 结构化归属：插件代理工具为 "plugin:<插件ID>"，其余为空；供能力推荐按插件分组，不是授权依据
    provider_id: str = ""
    default_deferred: bool = False
    deferred_summary: str = ""

    # LLM: 声明默认收起却没有用途句时拒绝构造，避免模型在目录里只看到一个名字、不知道何时该加载；只做本对象校验，无副作用。
    # 函数用途: 规范用途句的首尾空白，并检查“默认收起”声明是否带了用途句。
    def __post_init__(self) -> None:
        summary = str(self.deferred_summary or "").strip()
        if type(self.default_deferred) is not bool:
            raise ValueError("tool hint default_deferred must be a bool")
        if self.default_deferred and not summary:
            raise ValueError("default_deferred tool hint requires deferred_summary")
        _set_hints_deferred_summary(self, summary)


_set_hints_deferred_summary = slot_setter(ToolModelHints, "deferred_summary")


@fast_frozen
@dataclass(frozen=True, slots=True)
class ToolModelSpec:
    """The single model-visible definition of one tool."""

    name: str
    description: str
    input_schema: dict[str, Any]
    schema_hash: str = ""
    hints: ToolModelHints = field(default_factory=ToolModelHints)

    def __post_init__(self) -> None:
        name = str(self.name or "").strip()
        description = str(self.description or "").strip()
        if not name:
            raise ValueError("tool model spec name is required")
        if not description:
            raise ValueError(f"tool model spec description is required: {name}")
        if not isinstance(self.input_schema, dict):
            raise ValueError(f"tool input_schema must be an object: {name}")
        schema = canonicalize_tool_input_schema(self.input_schema)
        digest = tool_schema_hash(schema)
        supplied = str(self.schema_hash or "").strip()
        if supplied and supplied != digest:
            raise ValueError(f"tool schema_hash mismatch: {name}")
        _set_spec_name(self, name)
        _set_spec_description(self, description)
        _set_spec_input_schema(self, schema)
        _set_spec_schema_hash(self, digest)

    def assert_schema_hash(self) -> None:
        if tool_schema_hash(self.input_schema) != self.schema_hash:
            raise ValueError(f"tool input_schema mutated after snapshot: {self.name}")

    @property
    def category(self) -> str:
        return self.hints.category

    @property
    def use_cases(self) -> list[str]:
        return list(self.hints.use_cases)

    @property
    def avoid_when(self) -> list[str]:
        return list(self.hints.avoid_when)

    @property
    def keywords(self) -> list[str]:
        return list(self.hints.keywords)

    @property
    def examples(self) -> list[str]:
        return list(self.hints.examples)

    @property
    def parameter_descriptions(self) -> dict[str, str]:
        """Derived catalog labels; ``input_schema`` remains the only declaration."""

        properties = self.input_schema.get("properties")
        if not isinstance(properties, dict):
            return {}
        return {
            str(name): str(value.get("description") or "")
            for name, value in properties.items()
            if isinstance(value, dict)
        }

    # LLM: 目录条目给模型看；超过 max_chars 截断并标注“已按 目录单条字数上限 截断”，不指向任何配置键。只读。
    # 函数用途: 把一个工具渲染成提示词工具目录里的一条精简说明。
    def render_catalog_entry(
        self,
        *,
        max_chars: int = 0,
    ) -> str:
        params = "、".join(self.parameter_descriptions) or "无"
        rendered = (
            f"- {self.name} [{self.category}]：{self.description}\n  关键参数：{params}"
        )
        return _truncate_rendered_tool_entry(
            rendered,
            max_chars=max_chars,
            label="目录单条字数上限",
        )

    # LLM: Recommended Tools 里的详细条目；超过 max_chars 截断并标注“已按 工具详情字数上限 截断”。只读。
    # 函数用途: 把一个推荐工具渲染成带参数说明的条目。
    def render_recommended_entry(self, *, max_chars: int = 0) -> str:
        params = (
            "\n".join(
                f"  - {name}: {description}"
                for name, description in self.parameter_descriptions.items()
            )
            or "  - 无"
        )
        rendered = f"- {self.name} [{self.category}]：{self.description}\n  参数：\n{params}"
        return _truncate_rendered_tool_entry(
            rendered,
            max_chars=max_chars,
            label="工具详情字数上限",
        )

    # LLM: full 目录模式下的完整说明（用途、参数、示例、避免场景）；截断标注与推荐条目相同。只读。
    # 函数用途: 把一个工具渲染成完整手册式条目。
    def render_detail_entry(self, *, max_chars: int = 0) -> str:
        params = (
            "\n".join(
                f"  - {name}: {description}"
                for name, description in self.parameter_descriptions.items()
            )
            or "  - 无"
        )
        examples = "\n".join(f"  - {item}" for item in self.hints.examples) or "  - 无"
        use_cases = "\n".join(f"  - {item}" for item in self.hints.use_cases) or "  - 无"
        avoid_when = "\n".join(f"  - {item}" for item in self.hints.avoid_when) or "  - 无"
        rendered = (
            f"## {self.name}\n"
            f"类别：{self.category}\n"
            f"一句话说明：{self.description}\n"
            f"适合在这些时候用：\n{use_cases}\n"
            f"关键参数：\n{params}\n"
            f"示例：\n{examples}\n"
            f"这些场景别优先选它：\n{avoid_when}"
        )
        return _truncate_rendered_tool_entry(
            rendered,
            max_chars=max_chars,
            label="工具详情字数上限",
        )


_set_spec_name = slot_setter(ToolModelSpec, "name")
_set_spec_description = slot_setter(ToolModelSpec, "description")
_set_spec_input_schema = slot_setter(ToolModelSpec, "input_schema")
_set_spec_schema_hash = slot_setter(ToolModelSpec, "schema_hash")


def tool_schema_hash(schema: dict[str, Any]) -> str:
    payload = hot_json.dumps(
        schema,
        ensure_ascii=False,
        sort_keys=True,
        compact=True,
    )
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


# LLM: effect resolver 是工具副作用的唯一声明源；command 解析结果和结构化参数下限必须取最高等级。
# 类用途: 声明工具默认副作用、参数变体副作用，以及是否需要解析 shell 命令。
@fast_frozen
@dataclass(frozen=True, slots=True)
class EffectResolverPolicy:
    default_effect: str = "read_only"
    by_parameter: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = ()
    by_parameter_combinations: tuple[
        tuple[tuple[tuple[str, str], ...], str], ...
    ] = ()
    strategy: str = "declared"
    command_parameter: str = ""

    # LLM: 规范化后的 mapping 会进入授权、并发、验证和统计多条链路，不得容忍重复或未知 effect。
    # 函数用途: 校验并固化副作用策略；命令策略可叠加结构化参数的风险下限。
    def __post_init__(self) -> None:
        effect = str(self.default_effect or "").strip().lower()
        strategy = str(self.strategy or "declared").strip().lower()
        if effect not in {"read_only", "mutating", "dangerous"}:
            raise ValueError(f"invalid default tool effect: {effect}")
        if strategy not in {"declared", "command"}:
            raise ValueError(f"invalid tool effect strategy: {strategy}")
        command_parameter = str(self.command_parameter or "").strip()
        if strategy == "command" and not command_parameter:
            raise ValueError("command effect strategy requires command_parameter")
        if strategy == "declared" and command_parameter:
            raise ValueError("declared effect strategy cannot carry command_parameter")
        normalized_mappings: list[tuple[str, tuple[tuple[str, str], ...]]] = []
        seen_fields: set[str] = set()
        for raw_field_name, variants in self.by_parameter:
            field_name = str(raw_field_name or "").strip()
            if not field_name:
                raise ValueError("effect parameter name is required")
            if field_name in seen_fields:
                raise ValueError(f"duplicate effect parameter mapping: {field_name}")
            seen_fields.add(field_name)
            normalized_variants: list[tuple[str, str]] = []
            seen_values: set[str] = set()
            for raw_value, raw_resolved in variants:
                value = str(raw_value)
                resolved = str(raw_resolved or "").strip().lower()
                if value in seen_values:
                    raise ValueError(f"duplicate effect parameter value: {field_name}={value}")
                seen_values.add(value)
                if resolved not in {
                    "read_only",
                    "mutating",
                    "dangerous",
                }:
                    raise ValueError(f"invalid parameter-resolved effect: {resolved}")
                normalized_variants.append((value, resolved))
            if not normalized_variants:
                raise ValueError(f"effect parameter mapping is empty: {field_name}")
            normalized_mappings.append((field_name, tuple(normalized_variants)))
        normalized_combinations: list[tuple[tuple[tuple[str, str], ...], str]] = []
        seen_combinations: set[tuple[tuple[str, str], ...]] = set()
        for raw_conditions, raw_resolved in self.by_parameter_combinations:
            conditions: list[tuple[str, str]] = []
            seen_condition_fields: set[str] = set()
            for raw_field_name, raw_value in raw_conditions:
                field_name = str(raw_field_name or "").strip()
                if not field_name or field_name in seen_condition_fields:
                    raise ValueError("invalid effect combination parameter fields")
                seen_condition_fields.add(field_name)
                conditions.append((field_name, str(raw_value)))
            normalized_conditions = tuple(sorted(conditions))
            resolved = str(raw_resolved or "").strip().lower()
            if not normalized_conditions or normalized_conditions in seen_combinations:
                raise ValueError("invalid or duplicate effect parameter combination")
            if resolved not in {"read_only", "mutating", "dangerous"}:
                raise ValueError(f"invalid combination-resolved effect: {resolved}")
            seen_combinations.add(normalized_conditions)
            normalized_combinations.append((normalized_conditions, resolved))
        _set_effect_policy_default_effect(self, effect)
        _set_effect_policy_strategy(self, strategy)
        _set_effect_policy_command_parameter(self, command_parameter)
        _set_effect_policy_by_parameter(self, tuple(normalized_mappings))
        _set_effect_policy_by_parameter_combinations(self, tuple(normalized_combinations))


_set_effect_policy_default_effect = slot_setter(EffectResolverPolicy, "default_effect")
_set_effect_policy_strategy = slot_setter(EffectResolverPolicy, "strategy")
_set_effect_policy_command_parameter = slot_setter(EffectResolverPolicy, "command_parameter")
_set_effect_policy_by_parameter = slot_setter(EffectResolverPolicy, "by_parameter")
_set_effect_policy_by_parameter_combinations = slot_setter(EffectResolverPolicy, "by_parameter_combinations")


# LLM: 强制本人确认可限定到原 effect 类型；空集合保持所有调用 always 的旧合同，不能由模型输入修改。
# 类用途: 声明工具的审批强度与受确认的副作用范围，供 ActionPolicy 和注册校验同源读取。
@fast_frozen
@dataclass(frozen=True, slots=True)
class ApprovalPolicy:
    mode: str = "dangerous"
    # LLM: 声明哪些公开参数的哪些值代表"可被用户长期允许的一类操作"（如 background_listen_scope=lan）。命中时审批请求
    #   带 grant_key 并多出 approved_owner 选项；自主模式不放行未授权的这类调用。只能声明 schema 里的公开参数。
    owner_grant_parameters: tuple[tuple[str, tuple[str, ...]], ...] = ()
    always_effects: tuple[str, ...] = ()
    require_human: bool = False

    # LLM: 校验仅固化宿主声明，无状态或授权副作用；非 always 的策略不能用 effect 名单改变语义。
    # 函数用途: 规范化审批策略，拒绝未知副作用声明并保留原默认行为。
    def __post_init__(self) -> None:
        mode = str(self.mode or "").strip().lower()
        if mode not in {"never", "dangerous", "mutating", "always"}:
            raise ValueError(f"invalid tool approval mode: {mode}")
        _set_approval_policy_mode(self, mode)
        if type(self.require_human) is not bool or self.require_human and mode != "always":
            raise ValueError("human confirmation requires an always approval policy")
        effects = tuple(self.always_effects)
        if (effects and mode != "always") or any(value not in {"read_only", "mutating", "dangerous"} for value in effects):
            raise ValueError("always effects require an always policy and valid effects")
        _set_approval_policy_always_effects(self, tuple(dict.fromkeys(effects)))
        declared = []
        for item in self.owner_grant_parameters:
            name, values = item
            allowed = tuple(str(value) for value in values)
            if not str(name).strip() or not allowed or any(not value.strip() for value in allowed):
                raise ValueError("owner grant parameter requires a name and non-empty values")
            declared.append((str(name), allowed))
        _set_approval_policy_owner_grant_parameters(self, tuple(declared))


_set_approval_policy_mode = slot_setter(ApprovalPolicy, "mode")
_set_approval_policy_always_effects = slot_setter(ApprovalPolicy, "always_effects")
_set_approval_policy_owner_grant_parameters = slot_setter(ApprovalPolicy, "owner_grant_parameters")


# LLM: sandbox policy 必须显式声明哪些结构化动作会越过当前隔离边界，授权层不得按工具名猜。
# 类用途: 声明工具是否需要 sandbox，以及哪些参数变体不能因有 sandbox 而免审批。
@fast_frozen
@dataclass(frozen=True, slots=True)
class SandboxPolicy:
    mode: str = "inherit"
    contained_by_parameter: tuple[tuple[str, tuple[str, ...]], ...] = ()

    # LLM: contained 是经工具作者核验的正向变体白名单；不能用 required 标签默认豁免未知外部副作用。
    # 函数用途: 校验沙箱和明确受包含的操作变体，未声明的变体继续正常审批。
    def __post_init__(self) -> None:
        mode = str(self.mode or "").strip().lower()
        if mode not in {"inherit", "required", "none"}:
            raise ValueError(f"invalid tool sandbox mode: {mode}")
        if mode != "required" and self.contained_by_parameter:
            raise ValueError("sandbox contained mappings require mode=required")
        normalized_mappings: list[tuple[str, tuple[str, ...]]] = []
        seen_fields: set[str] = set()
        for raw_field_name, raw_values in self.contained_by_parameter:
            field_name = str(raw_field_name or "").strip()
            if not field_name:
                raise ValueError("sandbox contained parameter name is required")
            if field_name in seen_fields:
                raise ValueError(f"duplicate sandbox contained parameter: {field_name}")
            seen_fields.add(field_name)
            values = tuple(str(value).strip() for value in raw_values if str(value).strip())
            if not values or len(values) != len(set(values)):
                raise ValueError(f"invalid sandbox contained values: {field_name}")
            normalized_mappings.append((field_name, values))
        _set_sandbox_policy_mode(self, mode)
        _set_sandbox_policy_contained_by_parameter(self, tuple(normalized_mappings))


_set_sandbox_policy_mode = slot_setter(SandboxPolicy, "mode")
_set_sandbox_policy_contained_by_parameter = slot_setter(SandboxPolicy, "contained_by_parameter")


# LLM: required 只是要求沙箱，不证明网络、输入和派生进程等效果受包含；仅精确匹配全部正向变体才能豁免。
# 函数用途: 判断已核验的具体控制动作是否可按沙箱包含处理，默认不豁免。
def sandbox_effect_is_contained(policy: SandboxPolicy, arguments: object) -> bool:
    if policy.mode != "required" or not policy.contained_by_parameter:
        return False
    values = arguments if isinstance(arguments, dict) else {}
    for field_name, contained_values in policy.contained_by_parameter:
        if field_name not in values:
            return False
        value = _parameter_variant(values.get(field_name))
        if value not in contained_values:
            return False
    return True


@fast_frozen
@dataclass(frozen=True, slots=True)
class IdempotencyPolicy:
    scope: str = ""

    def __post_init__(self) -> None:
        scope = str(self.scope or "").strip().lower()
        if scope not in {"", "operation", "business"}:
            raise ValueError(f"invalid tool idempotency scope: {scope}")
        _set_idempotency_policy_scope(self, scope)


_set_idempotency_policy_scope = slot_setter(IdempotencyPolicy, "scope")


@fast_frozen
@dataclass(frozen=True, slots=True)
class TimeoutPolicy:
    seconds: int = 0

    def __post_init__(self) -> None:
        _set_timeout_policy_seconds(self, max(0, int(self.seconds or 0)))


_set_timeout_policy_seconds = slot_setter(TimeoutPolicy, "seconds")


@fast_frozen
@dataclass(frozen=True, slots=True)
class ConcurrencyPolicy:
    mode: str = "serial"
    control_lane: bool = False
    control_lane_actions: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.mode not in {"serial", "parallel_safe", "barrier"}:
            raise ValueError(f"invalid tool concurrency mode: {self.mode}")
        if type(self.control_lane) is not bool:
            raise ValueError("tool concurrency control_lane must be a bool")
        actions = tuple(str(item or "").strip() for item in self.control_lane_actions if str(item or "").strip())
        _set_concurrency_policy_control_lane_actions(self, actions)


_set_concurrency_policy_control_lane_actions = slot_setter(ConcurrencyPolicy, "control_lane_actions")


class ResourceScopeResolutionError(RuntimeError):
    """seq 269 #3：工具 effective_resource_scopes hook 在 claim 前解析失败。

    hook 内部正常的「解析失败」必须自己保守锁稳定域（绝不空锁）；能抛出本
    异常说明 hook 实现缺陷。executor 收到后 fail-closed 拒绝执行（
    TOOL_RESOURCE_SCOPE_RESOLUTION_FAILED），绝不静默降级成无保护执行。
    """


@fast_frozen
@dataclass(frozen=True, slots=True)
class ResourceScopePolicy:
    mode: str = "from_arguments"
    parameter_names: tuple[str, ...] = ()
    static_scopes: tuple[str, ...] = ()
    # seq 248 #6：参数值类型显式区分 path/logical。path = 真实物理写根，
    # 归一化锁 "workspace:{canonical_path}"；logical = 逻辑 ID（session_id/
    # artifact_ref 等），投影 "logical:{name}:{value}" 文本 scope，绝不 resolve
    # 成 workspace 路径（此前所有字符串都被当路径锁错根）。缺省按 path。
    parameter_kinds: dict[str, str] = field(default_factory=dict)
    # seq 266 #1：资源域别名映射——参数名 → 同一底层资源域（run_id/run_ids/
    # target_id → "agent_run"）。锁的是「同一资源」，不是「参数名+原值」；
    # 投影 "logical:{domain}:{strip(value)}"。域名即参数名时无需映射。
    resource_domains: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        mode = str(self.mode or "").strip().lower()
        if mode not in {"none", "from_arguments", "declared"}:
            raise ValueError(f"invalid resource scope mode: {mode}")
        parameter_names = tuple(
            str(item).strip() for item in self.parameter_names if str(item).strip()
        )
        static_scopes = tuple(str(item).strip() for item in self.static_scopes if str(item).strip())
        kinds = {
            str(name).strip(): str(kind or "").strip().lower()
            for name, kind in (self.parameter_kinds or {}).items()
            if str(name).strip()
        }
        for name, kind in kinds.items():
            if kind not in {"path", "logical"}:
                raise ValueError(
                    f"invalid resource scope parameter kind for {name!r}: {kind!r}"
                )
        domains = {
            str(name).strip(): str(domain or "").strip()
            for name, domain in (self.resource_domains or {}).items()
            if str(name).strip() and str(domain or "").strip()
        }
        for name, domain in domains.items():
            if domain == name:
                raise ValueError(
                    f"resource domain for {name!r} equals parameter name; omit it"
                )
        if len(set(parameter_names)) != len(parameter_names):
            raise ValueError("resource scope parameter names must be unique")
        if set(kinds) - set(parameter_names):
            raise ValueError(
                "resource scope parameter_kinds names must be subset of parameter_names"
            )
        if set(domains) - set(parameter_names):
            raise ValueError(
                "resource scope resource_domains names must be subset of parameter_names"
            )
        if len(set(static_scopes)) != len(static_scopes):
            raise ValueError("declared resource scopes must be unique")
        if mode == "none" and (parameter_names or static_scopes):
            raise ValueError("resource scope mode none cannot carry scopes")
        if mode == "from_arguments" and static_scopes:
            raise ValueError("from_arguments resource scopes cannot carry static_scopes")
        if mode == "declared" and parameter_names:
            raise ValueError("declared resource scopes cannot carry parameter_names")
        if mode == "declared" and not static_scopes:
            raise ValueError("declared resource scope mode requires static_scopes")
        _set_scope_policy_mode(self, mode)
        _set_scope_policy_parameter_names(self, parameter_names)
        _set_scope_policy_static_scopes(self, static_scopes)
        _set_scope_policy_parameter_kinds(self, kinds)
        # seq 269 #2：规范化后的 domains 必须写回——校验用的是规范化值，
        # 运行时投影（workspace_scopes / models 回落路径）也必须是同一份；
        # 漏写回会让带空格的参数名键永远查不到映射、静默退化成参数名域
        # （校验过了但运行时没用上）。
        _set_scope_policy_resource_domains(self, domains)


_set_scope_policy_mode = slot_setter(ResourceScopePolicy, "mode")
_set_scope_policy_parameter_names = slot_setter(ResourceScopePolicy, "parameter_names")
_set_scope_policy_static_scopes = slot_setter(ResourceScopePolicy, "static_scopes")
_set_scope_policy_parameter_kinds = slot_setter(ResourceScopePolicy, "parameter_kinds")
_set_scope_policy_resource_domains = slot_setter(ResourceScopePolicy, "resource_domains")


@fast_frozen
@dataclass(frozen=True, slots=True)
class OutputPolicy:
    refs: tuple[str, ...] = ()
    trust: str = "runtime"
    redaction: str = "default"

    def __post_init__(self) -> None:
        trust = str(self.trust or "").strip().lower()
        redaction = str(self.redaction or "").strip().lower()
        if trust not in {"runtime", "external_data"}:
            raise ValueError(f"invalid tool output trust: {trust}")
        if redaction not in {"default", "source_code"}:
            raise ValueError(f"invalid tool output redaction: {redaction}")
        _set_output_policy_trust(self, trust)
        _set_output_policy_redaction(self, redaction)


_set_output_policy_trust = slot_setter(OutputPolicy, "trust")
_set_output_policy_redaction = slot_setter(OutputPolicy, "redaction")


@fast_frozen
@dataclass(frozen=True, slots=True)
class AvailabilityPolicy:
    mode: str = "handler_probe"

    def __post_init__(self) -> None:
        mode = str(self.mode or "").strip().lower()
        if mode not in {"handler_probe", "always"}:
            raise ValueError(f"invalid availability mode: {mode}")
        _set_availability_policy_mode(self, mode)


_set_availability_policy_mode = slot_setter(AvailabilityPolicy, "mode")


# LLM: 输入用途只能由宿主工具声明；元数据 URL 不产生网络许可，实际连接仍走原 URL/DNS/重定向守门。
# 类用途: 声明内部注入、默认参数以及仅用于绑定用途的 URL 字段。
@dataclass(frozen=True)
class ToolInputPolicy:
    internal_parameters: tuple[str, ...] = ()
    safe_parameter_defaults: tuple[tuple[str, Any], ...] = ()
    trusted_parameter_bindings: tuple[tuple[str, TrustedParameterBinding], ...] = ()
    local_file_url_parameters: tuple[str, ...] = ()
    metadata_url_parameters: tuple[str, ...] = ()
    schema_error_code: str = ""


# LLM: 条件只读模型 schema 已声明的字符串参数；比较器是宿主代码枚举，不执行表达式、不解释用户自然语言。
# 类用途: 为某类结构化工具动作声明何时需要先绑定持久任务。
@dataclass(frozen=True)
class ToolParameterCondition:
    field: str
    operator: str
    value: str = ""

    # LLM: 禁止隐式强转或可执行谓词；注册时由同一 ToolRuntime 再核对字段与模型 schema。
    # 函数用途: 拒绝空字段、未知比较和非字符串条件。
    def __post_init__(self) -> None:
        if not isinstance(self.field, str) or not self.field or self.field != self.field.strip():
            raise ValueError("tool parameter condition requires exact field")
        if self.operator not in {"equals", "nonempty_string"} or not isinstance(self.value, str):
            raise ValueError("invalid tool parameter condition")
        if self.operator == "nonempty_string" and self.value:
            raise ValueError("nonempty condition cannot carry a comparison value")

    # LLM: 只匹配实际字符串值；bool、对象及缺参均不满足，避免类型投影悄悄改变任务状态。
    # 函数用途: 判断一组工具实参是否满足本条声明。
    def matches(self, arguments: dict[str, object]) -> bool:
        actual = arguments.get(self.field)
        return isinstance(actual, str) and (
            actual == self.value if self.operator == "equals" else bool(actual.strip())
        )


# LLM: 每次执行沿同一冻结策略；条件晋升只追加到原布尔语义，不能改变授权、效果分类或工作区写权限。
# 类用途: 声明文件写入目标及可计量的内联正文。
@fast_frozen
@dataclass(frozen=True, slots=True)
class FileWritePolicy:
    path_parameter: str = ""
    patch_parameter: str = ""
    streamed_content_parameter: str = ""

    def __post_init__(self) -> None:
        if bool(self.path_parameter) == bool(self.patch_parameter):
            raise ValueError("file write policy requires exactly one path or patch parameter")
        if self.streamed_content_parameter and not self.path_parameter:
            raise ValueError("streamed file content requires a direct path parameter")
        if self.streamed_content_parameter and self.streamed_content_parameter == self.path_parameter:
            raise ValueError("streamed file content and path require distinct parameters")


@fast_frozen
@dataclass(frozen=True, slots=True)
class CommandInputPolicy:
    """声明受基础命令路径保护的命令正文及工作目录参数。"""

    command_parameter: str
    cwd_parameter: str


# 类用途: 汇集工具的执行边界与可按结构化参数触发的持久任务绑定。
@fast_frozen
@dataclass(frozen=True, slots=True)
class ToolRuntimePolicy:
    effect_resolver: EffectResolverPolicy
    approval_policy: ApprovalPolicy = field(default_factory=ApprovalPolicy)
    sandbox_policy: SandboxPolicy = field(default_factory=SandboxPolicy)
    idempotency_policy: IdempotencyPolicy = field(default_factory=IdempotencyPolicy)
    timeout_policy: TimeoutPolicy = field(default_factory=TimeoutPolicy)
    concurrency_policy: ConcurrencyPolicy = field(default_factory=ConcurrencyPolicy)
    resource_scopes: ResourceScopePolicy = field(default_factory=ResourceScopePolicy)
    output_policy: OutputPolicy = field(default_factory=OutputPolicy)
    availability_policy: AvailabilityPolicy = field(default_factory=AvailabilityPolicy)
    input_policy: ToolInputPolicy = field(default_factory=ToolInputPolicy)
    promotes_task: bool = False
    # 执行锁声明(问题6):此工具是否写当前 conversation workspace 目录。与 effect
    # 正交——wait/派工/审计发布是 mutating(改内部状态)但不写 workspace 文件,
    # 声明 False 即豁免执行锁,不再维护手写工具名名单(新写工具在注册处声明)。
    mutates_workspace: bool = False
    promotes_task_when: tuple[ToolParameterCondition, ...] = ()
    # 宿主生命周期控制可豁免排空计数，但不能作为受托只读操作。
    allow_delegated_read_only: bool = True
    file_write: FileWritePolicy | None = None
    command_input: CommandInputPolicy | None = None

    @property
    def writes_files(self) -> bool:
        return self.file_write is not None

    @property
    def streams_file_content(self) -> bool:
        return bool(self.file_write and self.file_write.streamed_content_parameter)

    @property
    def executes_commands(self) -> bool:
        return self.command_input is not None

    # LLM: 条件必须不可变且均为宿主构造；空集合维持原 promotes_task 开关，不作为真命题自动晋升。
    # 函数用途: 验证条件集合并拒绝同参数的矛盾重复定义。
    def __post_init__(self) -> None:
        if type(self.allow_delegated_read_only) is not bool:
            raise ValueError("allow_delegated_read_only must be a boolean")
        if self.file_write is not None and not isinstance(self.file_write, FileWritePolicy):
            raise ValueError("file_write must be a FileWritePolicy")
        if self.command_input is not None and not isinstance(self.command_input, CommandInputPolicy):
            raise ValueError("command_input must be a CommandInputPolicy")
        conditions = self.promotes_task_when
        if not isinstance(conditions, tuple) or any(not isinstance(item, ToolParameterCondition) for item in conditions):
            raise ValueError("task promotion conditions must be an immutable tuple")
        if len({item.field for item in conditions}) != len(conditions):
            raise ValueError("task promotion condition fields must be unique")


# LLM: 原无条件 True 优先；否则全部条件同时匹配才晋升，无条件集合返回 False，不按工具名或文本猜行为。
# 函数用途: 在原工具执行缝隙决定本次结构化动作是否先绑定任务。
def tool_promotes_task(policy: ToolRuntimePolicy, arguments: object) -> bool:
    if policy.promotes_task is True:
        return True
    values = arguments if isinstance(arguments, dict) else {}
    return bool(policy.promotes_task_when) and all(condition.matches(values) for condition in policy.promotes_task_when)


# LLM: 所有 effect 消费者必须共用这个解析入口；command 分类与参数 mapping 取风险最高值。
# 函数用途: 从工具策略和本次结构化参数计算真实副作用等级。
def tool_effect_for_runtime_policy(
    policy: ToolRuntimePolicy,
    arguments: object,
) -> str:
    """Resolve an effect from exact structured arguments and manifest policy."""

    values = arguments if isinstance(arguments, dict) else {}
    resolver = policy.effect_resolver
    matched: list[str] = []
    if resolver.strategy == "command":
        from ..contracts.gates.command_policy import analyze_command

        matched.append(analyze_command(values.get(resolver.command_parameter)).resolved_effect)
    for field_name, variants in resolver.by_parameter:
        if field_name not in values:
            continue
        value = _parameter_variant(values.get(field_name))
        mapping = {str(key): str(effect).strip().lower() for key, effect in variants}
        if value in mapping:
            matched.append(mapping[value])
    for conditions, effect in resolver.by_parameter_combinations:
        if all(
            _parameter_variant(values.get(field_name)) == expected
            for field_name, expected in conditions
        ):
            matched.append(effect)
    if not matched:
        return resolver.default_effect
    rank = {"read_only": 0, "mutating": 1, "dangerous": 2}
    return max(matched, key=rank.__getitem__)


# LLM: effect 和 sandbox mapping 必须共用同一个布尔/标量规范化，避免 True 与 "true" 分裂授权结果。
# 函数用途: 把一个结构化参数值转成 policy mapping 使用的精确字符串。
def _parameter_variant(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    return str(value).strip()


def resource_scopes_for_runtime_policy(
    policy: ToolRuntimePolicy,
    arguments: object,
    *,
    additional_scopes: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Project stable resource identities from the canonical runtime policy."""

    values = arguments if isinstance(arguments, dict) else {}
    scope_policy = policy.resource_scopes
    scopes = list(scope_policy.static_scopes)
    if scope_policy.mode == "from_arguments":
        # seq 266 #1：与权威路径同一资源语义——参数名映射到资源域后再投影
        # （run_id/run_ids → agent_run），避免同一 run 的不同参数入口投影出
        # 不同 scope；先 strip 再构造，杜绝首尾空格别名绕过。
        domains = scope_policy.resource_domains or {}
        for name in scope_policy.parameter_names:
            value = values.get(name)
            for item in value if isinstance(value, list) else [value]:
                text = str(item or "").strip()
                if text:
                    domain = domains.get(name) or name
                    scopes.append(f"{domain}:{text}")
    scopes.extend(str(item).strip() for item in additional_scopes if str(item).strip())
    return tuple(dict.fromkeys(scopes))


def host_error_facts(value: object) -> dict[str, Any]:
    """校验宿主公开错误的独立展示事实；不接收权限、重试或副作用控制字段。"""
    if not isinstance(value, dict) or not value:
        return {}
    code, status = value.get('code'), value.get('http_status')
    if (set(value) - {'source', 'code', 'http_status', 'next_action'}
            or value.get('source') != 'business_host'
            or not isinstance(code, str) or not re.fullmatch(r'[A-Z][A-Z0-9_]{0,127}', code)
            or type(status) is not int or not 400 <= status <= 599
            or 'next_action' in value and (not isinstance(value['next_action'], str)
                or len(value['next_action']) > 2048)):
        return {}
    return dict(value)


def source_effect_facts(value: object) -> dict[str, Any]:
    """受信宿主回执的有界展示旁证；不授予执行、重试或副作用收敛权限。"""
    if not isinstance(value, dict) or not value:
        return {}
    try:
        valid_ids = (isinstance(value.get('request_id'), str)
                     and 0 < len(value['request_id'].encode('utf-8')) <= 128
                     and (value.get('operation_id') is None or (isinstance(value['operation_id'], str)
                          and 0 < len(value['operation_id'].encode('utf-8')) <= 128)))
    except UnicodeError:
        return {}
    if (set(value) != {'source', 'action', 'request_id', 'operation_id', 'effect_outcome'}
            or value.get('source') != 'business_host'
            or not isinstance(value.get('effect_outcome'), str)
            or value['effect_outcome'] not in {'committed', 'running'}
            or not isinstance(value.get('action'), str)
            or not re.fullmatch(r'[a-z][a-z0-9_.]{0,127}', value['action'])
            or not valid_ids):
        return {}
    return dict(value)


@dataclass
class ToolHandlerOutcome:
    tool: str
    ok: bool
    output: str
    call_id: str = ""
    result_envelope: dict[str, Any] = field(default_factory=dict)
    error_code: str = ""
    # 原始工具/提供方报码必须保留；error_code 仍是控制流使用的归一化分类。
    reported_error_code: str = ""
    error_category: str = ""
    retryable: bool = False
    recommended_action: str = ""
    recovery_hint: str = ""
    # 只有工具实现或统一执行层能写这个机器事实；模型正文不得参与判断。
    # not_started=已证明未触发副作用，unknown=可能已触发，空值=沿通用错误合同处理。
    effect_outcome: str = ""
    effect_source_ref: str = ""
    # 会话运行时 host fact: whether this call reached the registered tool handler.
    # A replay/rejection can therefore succeed or fail with handler_executed=False.
    handler_executed: bool = False
    # The runtime layer that produced a failure. Empty on successful results.
    failure_stage: str = ""
    # End-to-end registry dispatch duration for this attempt, including pre-handler gates.
    duration_ms: int = 0
    # 宿主确认的结算时刻。只读来自实际 handler 返回，写入来自已提交的原操作回执。
    settled_at: float | None = field(default=None, kw_only=True, compare=False)
    # 可核实身份与阶段只由实际执行边界提供；保存失败不能清掉已经开始的原操作。
    operation_id: str = field(default="", kw_only=True)
    attempt_id: str = field(default="", kw_only=True)
    workflow_run_id: str = field(default="", kw_only=True)
    phase: str = field(default="", kw_only=True)
    component_receipts: tuple[dict[str, Any], ...] = field(default=(), kw_only=True)
    diagnostic_ref: str = field(default="", kw_only=True)
    # 仅由宿主实现显式提供公开错误事实；不参与权限、重试与调度，不从工具正文解析。
    host_error: dict[str, Any] = field(default_factory=dict, kw_only=True)
    source_effect: dict[str, Any] = field(default_factory=dict, kw_only=True)
    next_action: str = field(default="", kw_only=True)

    def __post_init__(self) -> None:
        self.host_error = host_error_facts(self.host_error)
        self.source_effect = source_effect_facts(self.source_effect)
        raw_next_action = self.next_action.strip() if isinstance(self.next_action, str) else ""
        self.next_action = redact_sensitive_text(raw_next_action[:2048]) if raw_next_action else ""
        if not isinstance(self.result_envelope, dict):
            self.result_envelope = {}
        else:
            self.result_envelope = dict(self.result_envelope)

        if self.output is None:
            self.output = ""
        elif not isinstance(self.output, str):
            self.output = str(self.output)

        self.handler_executed = bool(self.handler_executed)
        self.failure_stage = _normalized_tool_failure_stage(self.failure_stage)
        self.duration_ms = _nonnegative_duration_ms(self.duration_ms)
        self.error_code = str(self.error_code or "").strip()
        self.effect_outcome = str(self.effect_outcome or "").strip().lower()
        # failed=进程完整退出自报失败(确定性, 2026-08-15 长代码真机: unittest
        # 校验命令失败被归 unknown 导致任务死; 退出码+输出是结构化确定事实)。
        if self.effect_outcome not in {"", "not_started", "failed", "unknown"}:
            raise ValueError(f"invalid tool effect outcome: {self.effect_outcome}")
        if self.ok and self.effect_outcome:
            raise ValueError("successful tool result cannot report an incomplete effect outcome")
        self.effect_source_ref = str(self.effect_source_ref or "").strip()
        if self.ok:
            if self.failure_stage:
                raise ValueError("successful tool result cannot report a failure stage")
            self.error_code = ""
            self.reported_error_code = ""
            self.error_category = ""
            self.retryable = False
            self.recommended_action = ""
            self.recovery_hint = ""
            return
        # ``output`` is untrusted business/provider data.  It may contain JSON
        # that looks like host lifecycle metadata, but only explicit fields on
        # this handler-internal outcome may influence canonical control flow.
        reported_code = self.reported_error_code or self.error_code
        control_code = self.error_code or reported_code
        self.reported_error_code = str(reported_code or "UNKNOWN_ERROR").strip().upper()
        contract = error_contract(control_code) if control_code else error_contract("UNKNOWN_ERROR")
        self.error_code = control_code if control_code == "INTERNAL_ERROR" else contract.code
        self.error_category = contract.category
        self.retryable = False if self.effect_outcome == "unknown" else contract.retryable
        if self.effect_outcome == "unknown" and contract.recommended_action in {"retry", "retry_after_backoff"}:
            unknown_contract = error_contract("TOOL_OPERATION_OUTCOME_UNKNOWN")
            self.recommended_action = unknown_contract.recommended_action
            self.recovery_hint = unknown_contract.recovery_hint
        else:
            self.recommended_action = contract.recommended_action
            self.recovery_hint = contract.recovery_hint

    # LLM: prompt 结果必须同时展示工具状态与权威操作生命周期，不能只把提供方正文当终态。
    # 函数用途: 把一次工具结果渲染给下一轮模型，保留失败恢复动作和副作用核对引用。
    def render_for_prompt(self) -> str:
        parts = [self.render_status_header(), self.model_visible_output()]
        if not self.ok and self.recovery_hint:
            # recovery_hint comes only from the host-owned error taxonomy.  It is
            # therefore safe to show to the next model turn, unlike arbitrary
            # provider/tool error prose, and prevents blind retries when the
            # structured error code already tells us how to repair the call.
            parts.append(
                "[tool-recovery; "
                f"retryable={'true' if self.retryable else 'false'}; "
                f"hint={self.recovery_hint}]"
            )
        parts.append(self.render_execution_facts())
        return "\n".join(parts)

    # LLM: handler 可把完整正文留在 output 供统一归档，同时用有界 live_prompt_output 声明模型视图；该字段不是归档真相。
    # 函数用途: 返回当前模型应看到的工具正文预览；没有单独声明时继续使用原始 output。
    def model_visible_output(self) -> str:
        policy = self.result_envelope.get("tool_output_policy")
        if isinstance(policy, dict) and "live_prompt_output" in policy:
            value = policy.get("live_prompt_output")
            return str(value) if value is not None else ""
        return self.output

    def render_status_header(self) -> str:
        """Render the backward-compatible tool status and operation header."""

        status = "ok" if self.ok else "error"
        fields = [f"tool={self.tool}", f"status={status}"]
        if not self.ok and self.error_code:
            fields.extend(
                (
                    f"error_code={self.error_code}",
                    f"recommended_action={self.recommended_action}",
                )
            )
        operation = self.result_envelope.get("tool_operation")
        if isinstance(operation, dict):
            for source_key, prompt_key in (
                ("operation_id", "operation_id"),
                ("status", "operation_status"),
                ("action", "operation_action"),
            ):
                value = str(operation.get(source_key) or "").strip()
                if value:
                    fields.append(f"{prompt_key}={value}")
            if operation.get("replayed") is True:
                fields.append("operation_replayed=true")
        if self.effect_outcome:
            fields.append(f"effect_outcome={self.effect_outcome}")
        if self.effect_source_ref:
            fields.append(f"effect_source_ref={self.effect_source_ref[:240]}")
        return f"[{'; '.join(fields)}]"

    def render_execution_facts(self) -> str:
        """Render host-owned lifecycle facts outside any untrusted output body."""

        fields = [
            f"handler_executed={'true' if self.handler_executed else 'false'}",
        ]
        if self.failure_stage:
            fields.append(f"failure_stage={self.failure_stage}")
        fields.append(f"duration_ms={self.duration_ms}")
        return f"[tool-execution; {'; '.join(fields)}]"


def output_policy_for_outcome(
    policy: ToolRuntimePolicy,
    outcome: ToolHandlerOutcome,
) -> OutputPolicy:
    """Resolve the strictest host policy and handler-observed data boundary."""

    configured = policy.output_policy
    details = outcome.result_envelope if isinstance(outcome.result_envelope, dict) else {}
    observed = details.get("tool_output_policy")
    observed = observed if isinstance(observed, dict) else {}
    observed_trust = str(observed.get("trust") or "").strip().lower()
    observed_redaction = str(observed.get("redaction") or "").strip().lower()
    trust = configured.trust
    redaction = configured.redaction
    if observed_trust == "external_data":
        trust = "external_data"
    if observed_redaction == "default" or trust == "external_data":
        redaction = "default"
    return OutputPolicy(
        refs=configured.refs,
        trust=trust,
        redaction=redaction,
    )


def apply_tool_execution_facts(
    result: ToolHandlerOutcome,
    *,
    failure_stage: ToolFailureStage | str | None = None,
    handler_executed: bool | None = None,
    duration_ms: int | float | None = None,
) -> ToolHandlerOutcome:
    """Attach host-owned lifecycle facts at one explicit runtime boundary."""

    if handler_executed is not None:
        result.handler_executed = bool(handler_executed)
    if failure_stage is not None:
        stage = _normalized_tool_failure_stage(failure_stage)
        if result.ok and stage:
            raise ValueError("successful tool result cannot report a failure stage")
        result.failure_stage = stage
    if duration_ms is not None:
        result.duration_ms = _nonnegative_duration_ms(duration_ms)
    return result


def _normalized_tool_failure_stage(value: ToolFailureStage | str | object) -> str:
    if isinstance(value, ToolFailureStage):
        normalized = value.value
    else:
        normalized = str(value or "").strip().lower()
    if normalized not in {"", *_TOOL_FAILURE_STAGE_VALUES}:
        raise ValueError(f"invalid tool failure stage: {normalized}")
    return normalized


def _nonnegative_duration_ms(value: object) -> int:
    try:
        parsed = int(float(value or 0))
    except (TypeError, ValueError, OverflowError):
        raise ValueError("tool duration_ms must be a finite non-negative number") from None
    if parsed < 0:
        raise ValueError("tool duration_ms must be non-negative")
    return parsed


# LLM: 核对上下文只携带操作账本中的结构化事实；工具不能从用户措辞猜测动作是否已经发生。
# 类用途: 给可选的工具核对器提供同一业务操作的稳定身份和此前结果。
@dataclass(frozen=True)
class ToolOperationReconciliationContext:
    owner_id: str
    run_id: str
    task_id: str
    operation_id: str
    tool_name: str
    args_hash: str
    idempotency_key: str
    idempotency_scope: str
    prior_result: dict[str, Any] = field(default_factory=dict)
    # 首次消息发送时间，不是上传时间或 handler 开始时间；旧记录缺事实保持 None。
    first_dispatch_at: float | None = field(default=None, kw_only=True)
    component_receipts: tuple[dict[str, Any], ...] = field(default=(), kw_only=True)


# LLM: 核对器只能返回约定的机器结论；safe_to_retry 也必须来自已注册 provider 的结构化幂等能力。
# 类用途: 表示已成功、明确失败、未开始、可安全重放或仍不确定的核对结果。
@dataclass(frozen=True)
class ToolOperationReconciliation:
    outcome: str = "unknown"
    source_ref: str = ""
    result: ToolHandlerOutcome | None = None
    reason: str = ""


# LLM: This context is emitted only after the authoritative operation store has accepted a
# terminal status. Handlers may release private recovery state, but must not alter the result.
# 类用途: 把已经耐久结算的副作用操作身份交给工具做恢复材料回收；回收失败不推翻执行终态。
@dataclass(frozen=True)
class ToolOperationSettlementContext:
    owner_id: str
    run_id: str
    task_id: str
    operation_id: str
    tool_name: str
    args_hash: str
    idempotency_key: str
    idempotency_scope: str
    status: str
    source_ref: str = ""
    replayed: bool = False


# LLM: 可用性只描述当前进程的结构化就绪状态，绝不能承担 owner/任务授权，也不能运行有业务副作用的探针。
# 类用途: 统一表示工具能否在当前运行环境工作，并给最终执行复检提供稳定错误原因。
@dataclass(frozen=True)
class ToolAvailability:
    available: bool
    error_code: str = ""
    reason: str = ""

    # LLM: 默认工具是就绪的；具体工具只在有可证明的配置或进程缺口时覆盖为 unavailable。
    # 函数用途: 创建无错误信息的就绪结果，避免每个工具重复拼布尔状态。
    @classmethod
    def ready(cls) -> ToolAvailability:
        return cls(available=True)

    # LLM: 不可用原因是机器事实而非授权提示，调用方仍须先完成权限检查再展示它。
    # 函数用途: 创建标准 TOOL_UNAVAILABLE 结果，供 Schema 过滤和执行前复检共用。
    @classmethod
    def unavailable(
        cls,
        reason: str,
        *,
        error_code: str = "TOOL_UNAVAILABLE",
    ) -> ToolAvailability:
        return cls(available=False, error_code=error_code, reason=str(reason or "").strip())


# LLM: exposure 只描述工具是否进入模型表面；owner/user/group 权限已经在同一
# ToolRuntimeSnapshot 构造时收敛，禁止在目录投影里用主体类型做第二次白名单过滤。
# 类用途: 标记某个已授权运行时是否向模型展示，避免把用户身份和代理角色混成一套枚举。
@dataclass(frozen=True)
class ToolExposure:
    model_visible: bool = True


@dataclass(frozen=True)
class ToolRuntime:
    """One immutable binding of model definition, policy and business handler."""

    model_spec: ToolModelSpec
    runtime_policy: ToolRuntimePolicy
    handler: Any = field(compare=False, repr=False)
    availability: ToolAvailability = field(default_factory=ToolAvailability.ready)
    exposure: ToolExposure = field(default_factory=ToolExposure)

    def __post_init__(self) -> None:
        self.model_spec.assert_schema_hash()
        _validate_runtime_policy(self.model_spec, self.runtime_policy)
        handler_name = str(
            getattr(getattr(self.handler, "model_spec", None), "name", "") or ""
        ).strip()
        if handler_name and handler_name != self.model_spec.name:
            raise ValueError(
                f"tool handler/model name mismatch: {handler_name} != {self.model_spec.name}"
            )


# LLM: 本地文件 URL、owner 授权与条件晋升都必须指向 schema 里的公开参数；从 _validate_runtime_policy 拆出以守住函数长度，
#   新增"按参数名声明"的策略字段放这里校验。
# 函数用途: 核对策略里按参数名引用的字段确实存在于模型可见 schema。
def _validate_parameter_scoped_policies(
    model_spec: ToolModelSpec,
    public_names: set[str],
    runtime_policy: ToolRuntimePolicy,
) -> None:
    for name in runtime_policy.input_policy.local_file_url_parameters:
        _require_public_input_parameter(model_spec, public_names, name, "local file URL parameter")
    for name, _values in runtime_policy.approval_policy.owner_grant_parameters:
        _require_public_input_parameter(model_spec, public_names, name, "owner grant parameter")
    for condition in runtime_policy.promotes_task_when:
        _require_public_input_parameter(model_spec, public_names, condition.field, "task promotion condition")
        if condition.operator == "equals":
            _validate_runtime_default(model_spec, condition.field, condition.value)
        elif model_spec.input_schema["properties"][condition.field].get("type") != "string":
            raise ValueError(f"task promotion requires a string parameter: {model_spec.name}.{condition.field}")
    file_write = runtime_policy.file_write
    command_input = runtime_policy.command_input
    if file_write is None and command_input is None:
        return
    parameters: list[tuple[str, str]] = []
    if file_write:
        fields = (file_write.path_parameter, file_write.patch_parameter, file_write.streamed_content_parameter)
        parameters.extend((name, "file write") for name in fields if name)
    if command_input:
        parameters.extend(((command_input.command_parameter, "command input"),
                           (command_input.cwd_parameter, "command working directory")))
        effect_command = runtime_policy.effect_resolver.command_parameter
        if effect_command and effect_command != command_input.command_parameter:
            raise ValueError(f"command input and effect resolver require the same parameter: {model_spec.name}")
    for name, purpose in parameters:
        _require_public_input_parameter(model_spec, public_names, name, purpose)
        if model_spec.input_schema["properties"][name].get("type") != "string":
            raise ValueError(f"{purpose} requires a string parameter: {model_spec.name}.{name}")


# LLM: snapshot 构造是 policy 引用字段的唯一 fail-closed 入口；新增策略必须在此校验它们来自同一 schema。
# 函数用途: 核对一个工具的输入 schema 与副作用、sandbox、补参、资源等运行策略是否自洽。
def _validate_runtime_policy(
    model_spec: ToolModelSpec,
    runtime_policy: ToolRuntimePolicy,
) -> None:
    """Fail snapshot construction when policy fields contradict the sole schema."""

    properties = model_spec.input_schema.get("properties")
    if not isinstance(properties, dict):
        raise ValueError(f"tool input schema properties must be an object: {model_spec.name}")
    public_names = {str(name) for name in properties}
    policy = runtime_policy.input_policy
    for name in policy.metadata_url_parameters:
        _require_public_input_parameter(model_spec, public_names, name, "metadata URL")
        if properties[name].get("type") != "string":
            raise ValueError(f"metadata URL must be a string: {model_spec.name}.{name}")
    internal_names = {str(name) for name in policy.internal_parameters}
    if len(internal_names) != len(policy.internal_parameters) or "" in internal_names:
        raise ValueError(f"duplicate or empty internal parameter: {model_spec.name}")
    overlap = sorted(public_names & internal_names)
    if overlap:
        raise ValueError(
            f"internal parameters must not be model-visible: {model_spec.name}: {overlap}"
        )
    defaults = dict(policy.safe_parameter_defaults)
    bindings = dict(policy.trusted_parameter_bindings)
    if len(defaults) != len(policy.safe_parameter_defaults):
        raise ValueError(f"duplicate safe parameter default: {model_spec.name}")
    if len(bindings) != len(policy.trusted_parameter_bindings):
        raise ValueError(f"duplicate trusted parameter binding: {model_spec.name}")
    duplicate_completion = sorted(set(defaults) & set(bindings))
    if duplicate_completion:
        raise ValueError(
            f"parameter cannot have both default and trusted binding: {model_spec.name}: {duplicate_completion}"
        )
    for name, value in defaults.items():
        _require_public_input_parameter(model_spec, public_names, name, "safe default")
        _validate_runtime_default(model_spec, str(name), value)
    for name, binding in bindings.items():
        _require_runtime_input_parameter(
            model_spec,
            public_names,
            internal_names,
            name,
            "trusted binding",
        )
        if not isinstance(binding, TrustedParameterBinding) or not binding.source_refs:
            raise ValueError(f"invalid trusted parameter binding: {model_spec.name}.{name}")
        for source_ref in binding.source_refs:
            _validate_trusted_source_ref(model_spec.name, source_ref)
        for condition_name, _expected in binding.when:
            _require_public_input_parameter(
                model_spec,
                public_names,
                condition_name,
                f"trusted binding condition for {name}",
            )
    _validate_parameter_scoped_policies(model_spec, public_names, runtime_policy)
    resolver = runtime_policy.effect_resolver
    for field_name, _variants in resolver.by_parameter:
        _require_public_input_parameter(
            model_spec,
            public_names,
            field_name,
            "effect resolver",
        )
    for conditions, _effect in resolver.by_parameter_combinations:
        for field_name, _value in conditions:
            _require_public_input_parameter(
                model_spec,
                public_names,
                field_name,
                "combined effect resolver",
            )
    if resolver.command_parameter:
        _require_public_input_parameter(
            model_spec,
            public_names,
            resolver.command_parameter,
            "command effect resolver",
        )
    for field_name, _values in runtime_policy.sandbox_policy.contained_by_parameter:
        _require_public_input_parameter(
            model_spec,
            public_names,
            field_name,
            "sandbox contained effect",
        )
    for name in runtime_policy.resource_scopes.parameter_names:
        _require_runtime_input_parameter(
            model_spec,
            public_names,
            internal_names,
            name,
            "resource scope",
        )


def _require_runtime_input_parameter(
    model_spec: ToolModelSpec,
    public_names: set[str],
    internal_names: set[str],
    name: object,
    contract: str,
) -> None:
    field_name = str(name or "").strip()
    if not field_name or field_name not in public_names | internal_names:
        raise ValueError(
            f"{contract} references undeclared parameter: "
            f"{model_spec.name}.{field_name or '<empty>'}"
        )


def _require_public_input_parameter(
    model_spec: ToolModelSpec,
    public_names: set[str],
    name: object,
    contract: str,
) -> None:
    field_name = str(name or "").strip()
    if not field_name or field_name not in public_names:
        raise ValueError(
            f"{contract} references undeclared parameter: {model_spec.name}.{field_name or '<empty>'}"
        )


def _validate_runtime_default(
    model_spec: ToolModelSpec,
    name: str,
    value: Any,
) -> None:
    from .input_schema import validate_tool_input

    schema = model_spec.input_schema
    probe: dict[str, Any] = {
        "type": "object",
        "properties": clone_json_value(schema.get("properties") or {}),
        "required": [name],
        "additionalProperties": False,
    }
    for definitions_key in ("$defs", "definitions"):
        definitions = schema.get(definitions_key)
        if isinstance(definitions, dict):
            probe[definitions_key] = clone_json_value(definitions)
    validation = validate_tool_input({name: value}, probe)
    if not validation.ok:
        issues = ",".join(f"{issue.path}:{issue.keyword}" for issue in validation.issues[:4])
        raise ValueError(f"safe default violates schema: {model_spec.name}.{name}: {issues}")


def _validate_trusted_source_ref(tool_name: str, source_ref: object) -> None:
    text = str(source_ref or "").strip()
    parts = text.split(".")
    if (
        len(parts) < 2
        or parts[0] not in {"registry", "run_scope", "write_boundary"}
        or any(not part or not part.replace("_", "").isalnum() for part in parts)
    ):
        raise ValueError(f"invalid trusted source_ref: {tool_name}: {text or '<empty>'}")


# LLM: 发现入口不能被自适应展示收起；此集合不是权限白名单，只保护当前快照中本来存在的入口。
# 常量用途: 保留查找完整工具、Skill和自我目录的原发现路径；没有注册时不会凭空增加。
TOOL_DISCOVERY_ENTRY_NAMES = frozenset({"tool_search", "skill_search", "self_map"})


# LLM: 该快照固定原授权/就绪绑定及创建时展示策略；折叠类别、默认开关与可选展示名都不参与权限或snapshot_hash。
# 类用途: 保存真实工具集合与不可用原因，附带可忽略的展示投影；收起工具必须仍可经原搜索找回。
# The registry's deferred-search projection cache holds snapshots by weak reference (registry.py).
@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class ToolRuntimeSnapshot:
    run_id: str
    runtimes: tuple[ToolRuntime, ...]
    available_tool_names: frozenset[str]
    unavailable_tools: tuple[tuple[str, str, str], ...]
    allowed_tools: frozenset[str] | None
    owner_type: str = "main_agent"
    snapshot_hash: str = ""
    presentation_deferred_names: frozenset[str] | None = None
    presentation_shortlist_names: frozenset[str] | None = None
    # 展示事实不进入权限或 snapshot_hash；撤权后旧名字在 registry 投影时取当前快照交集。
    loaded_tool_names: tuple[str, ...] = ()
    preloaded_tool_names: tuple[str, ...] = ()
    catalog_specs: tuple[ToolModelSpec, ...] = ()
    deferred_categories: tuple[str, ...] = ()
    default_deferral_enabled: bool = False
    owner_network_ceiling: tuple[bool, NetworkEgressPolicy | None] | None = None
    # 宿主冻结的接入面（空串=通用接入面）及因接入面策略首轮直出的工具名；只影响展示，不进入权限或 snapshot_hash。
    surface: str = ""
    surface_eager_names: frozenset[str] = frozenset()
    _runtime_by_name: Mapping[str, ToolRuntime] = field(init=False, repr=False, compare=False)
    _unavailable_tool_names: frozenset[str] = field(init=False, repr=False, compare=False)
    schema_detail_scope_id: str = field(init=False, repr=False, compare=False)

    # LLM: 仅校验名称子集、不可变类型与原发现入口；有序加载/预载只是展示事实，不扩权或产生新注册代次。
    # 函数用途: 在创建快照或宿主替换展示投影时拒绝越界名称和无法找回的额外折叠。
    def __post_init__(self) -> None:
        index: dict[str, ToolRuntime] = {}
        for runtime in self.runtimes:
            name = runtime.model_spec.name
            if name in index:
                raise ValueError("tool runtime snapshot contains duplicate names")
            index[name] = runtime
        expected_available = frozenset(index)
        if self.available_tool_names != expected_available:
            raise ValueError("tool runtime snapshot available names do not match runtimes")
        unavailable_names = [str(item[0] or "").strip() for item in self.unavailable_tools]
        if len(unavailable_names) != len(set(unavailable_names)):
            raise ValueError("tool runtime snapshot contains duplicate unavailable names")
        if expected_available.intersection(unavailable_names):
            raise ValueError("tool runtime cannot be both available and unavailable")
        for ordered in (self.loaded_tool_names, self.preloaded_tool_names):
            if (type(ordered) is not tuple or any(type(name) is not str or not name.strip() for name in ordered)
                    or len(ordered) != len(set(ordered))):
                raise ValueError("tool discovery names must be an ordered immutable unique tuple")
        for selection in (self.presentation_deferred_names, self.presentation_shortlist_names):
            if selection is not None and (type(selection) is not frozenset or any(type(name) is not str for name in selection)
                                          or not selection.issubset(expected_available)):
                raise ValueError("tool presentation names must be an immutable subset of the runtime snapshot")
        if self.presentation_deferred_names:
            if self.presentation_deferred_names.intersection(TOOL_DISCOVERY_ENTRY_NAMES):
                raise ValueError("tool discovery entries cannot be deferred by presentation")
            search = index.get("tool_search")
            if search is None or not search.availability.available or not search.exposure.model_visible:
                raise ValueError("deferred tool presentation requires the original available tool_search")
        for runtime in self.runtimes:
            runtime.model_spec.assert_schema_hash()
        if (type(self.surface) is not str or type(self.surface_eager_names) is not frozenset
                or any(type(name) is not str for name in self.surface_eager_names)):
            raise ValueError("tool runtime snapshot surface facts must be immutable strings")
        ceiling = self.owner_network_ceiling
        if ceiling is not None and (
            type(ceiling) is not tuple or len(ceiling) != 2 or type(ceiling[0]) is not bool
            or (ceiling[1] is not None and not isinstance(ceiling[1], NetworkEgressPolicy))
        ):
            raise ValueError("invalid tool snapshot owner network ceiling")
        digest = _tool_runtime_snapshot_hash(self.run_id, self.runtimes, self.owner_type, ceiling)
        supplied = str(self.snapshot_hash or "").strip()
        if supplied and supplied != digest:
            raise ValueError("tool runtime snapshot hash mismatch")
        _set_snapshot_snapshot_hash(self, digest)
        _set_snapshot__runtime_by_name(self, MappingProxyType(index))
        _set_snapshot__unavailable_tool_names(self, frozenset(unavailable_names))
        # 每个详情源复用本授权范围；保留原游标的范围材料和编码。
        grants = None if self.allowed_tools is None else sorted(self.allowed_tools)
        detail_scope = hot_json.dumps((digest, self.surface, grants), ensure_ascii=False, compact=True)
        _set_snapshot_schema_detail_scope_id(self, hashlib.sha256(detail_scope.encode("utf-8")).hexdigest())

    def with_presentation(
        self,
        *,
        loaded_tool_names: tuple[str, ...] | None = None,
        preloaded_tool_names: tuple[str, ...] | None = None,
        presentation_deferred_names: frozenset[str] | None | object = ...,
        presentation_shortlist_names: frozenset[str] | None | object = ...,
    ) -> ToolRuntimeSnapshot:
        """Clone presentation-only fields while reusing the immutable runtime index when runtimes identity is unchanged."""
        next_loaded = self.loaded_tool_names if loaded_tool_names is None else loaded_tool_names
        next_preloaded = self.preloaded_tool_names if preloaded_tool_names is None else preloaded_tool_names
        next_deferred = (
            self.presentation_deferred_names
            if presentation_deferred_names is ...
            else presentation_deferred_names
        )
        next_shortlist = (
            self.presentation_shortlist_names
            if presentation_shortlist_names is ...
            else presentation_shortlist_names
        )
        expected_available = self.available_tool_names
        for ordered in (next_loaded, next_preloaded):
            if (
                type(ordered) is not tuple
                or any(type(name) is not str or not name.strip() for name in ordered)
                or len(ordered) != len(set(ordered))
            ):
                raise ValueError("tool discovery names must be an ordered immutable unique tuple")
        for selection in (next_deferred, next_shortlist):
            if selection is not None and (
                type(selection) is not frozenset
                or any(type(name) is not str for name in selection)
                or not selection.issubset(expected_available)
            ):
                raise ValueError("tool presentation names must be an immutable subset of the runtime snapshot")
        if next_deferred:
            if next_deferred.intersection(TOOL_DISCOVERY_ENTRY_NAMES):
                raise ValueError("tool discovery entries cannot be deferred by presentation")
            search = self._runtime_by_name.get("tool_search")
            if search is None or not search.availability.available or not search.exposure.model_visible:
                raise ValueError("deferred tool presentation requires the original available tool_search")
        cloned = object.__new__(ToolRuntimeSnapshot)
        _set_snapshot_run_id(cloned, self.run_id)
        _set_snapshot_runtimes(cloned, self.runtimes)
        _set_snapshot_owner_network_ceiling(cloned, self.owner_network_ceiling)
        _set_snapshot_available_tool_names(cloned, self.available_tool_names)
        _set_snapshot_unavailable_tools(cloned, self.unavailable_tools)
        _set_snapshot_allowed_tools(cloned, self.allowed_tools)
        _set_snapshot_snapshot_hash(cloned, self.snapshot_hash)
        _set_snapshot_owner_type(cloned, self.owner_type)
        _set_snapshot_loaded_tool_names(cloned, next_loaded)
        _set_snapshot_preloaded_tool_names(cloned, next_preloaded)
        _set_snapshot_presentation_deferred_names(cloned, next_deferred)
        _set_snapshot_presentation_shortlist_names(cloned, next_shortlist)
        _set_snapshot_catalog_specs(cloned, self.catalog_specs)
        _set_snapshot_deferred_categories(cloned, self.deferred_categories)
        _set_snapshot_default_deferral_enabled(cloned, self.default_deferral_enabled)
        _set_snapshot_surface(cloned, self.surface)
        _set_snapshot_surface_eager_names(cloned, self.surface_eager_names)
        _set_snapshot__runtime_by_name(cloned, self._runtime_by_name)
        _set_snapshot__unavailable_tool_names(cloned, self._unavailable_tool_names)
        _set_snapshot_schema_detail_scope_id(cloned, self.schema_detail_scope_id)
        return cloned

    @property
    def specs(self) -> tuple[ToolModelSpec, ...]:
        """Derived model specs; the runtime bindings remain the authority."""

        # 快照构造时已逐个核对 schema hash；这里每轮被读十余次，不再重复整份规范化哈希（S3）。
        # 按名查找 runtime() 与转换成供应商 Schema 时仍各自重核，原地篡改照旧在使用前被拒。
        return tuple(runtime.model_spec for runtime in self.runtimes)

    def tool_unavailable_in_scope(self, name: str) -> bool:
        return name in self._unavailable_tool_names and (self.allowed_tools is None or name in self.allowed_tools)

    def runtime(self, name: str) -> ToolRuntime | None:
        key = str(name or "").strip()
        if not key:
            return None
        runtime = self._runtime_by_name.get(key)
        if runtime is not None:
            runtime.model_spec.assert_schema_hash()
        return runtime


_set_snapshot__unavailable_tool_names = slot_setter(ToolRuntimeSnapshot, "_unavailable_tool_names")
_set_snapshot_snapshot_hash = slot_setter(ToolRuntimeSnapshot, "snapshot_hash")
_set_snapshot_schema_detail_scope_id = slot_setter(ToolRuntimeSnapshot, "schema_detail_scope_id")
_set_snapshot__runtime_by_name = slot_setter(ToolRuntimeSnapshot, "_runtime_by_name")
_set_snapshot_run_id = slot_setter(ToolRuntimeSnapshot, "run_id")
_set_snapshot_owner_network_ceiling = slot_setter(ToolRuntimeSnapshot, "owner_network_ceiling")
_set_snapshot_runtimes = slot_setter(ToolRuntimeSnapshot, "runtimes")
_set_snapshot_available_tool_names = slot_setter(ToolRuntimeSnapshot, "available_tool_names")
_set_snapshot_unavailable_tools = slot_setter(ToolRuntimeSnapshot, "unavailable_tools")
_set_snapshot_allowed_tools = slot_setter(ToolRuntimeSnapshot, "allowed_tools")
_set_snapshot_owner_type = slot_setter(ToolRuntimeSnapshot, "owner_type")
_set_snapshot_loaded_tool_names = slot_setter(ToolRuntimeSnapshot, "loaded_tool_names")
_set_snapshot_preloaded_tool_names = slot_setter(ToolRuntimeSnapshot, "preloaded_tool_names")
_set_snapshot_presentation_deferred_names = slot_setter(ToolRuntimeSnapshot, "presentation_deferred_names")
_set_snapshot_presentation_shortlist_names = slot_setter(ToolRuntimeSnapshot, "presentation_shortlist_names")
_set_snapshot_catalog_specs = slot_setter(ToolRuntimeSnapshot, "catalog_specs")
_set_snapshot_deferred_categories = slot_setter(ToolRuntimeSnapshot, "deferred_categories")
_set_snapshot_default_deferral_enabled = slot_setter(ToolRuntimeSnapshot, "default_deferral_enabled")
_set_snapshot_surface = slot_setter(ToolRuntimeSnapshot, "surface")
_set_snapshot_surface_eager_names = slot_setter(ToolRuntimeSnapshot, "surface_eager_names")


def _tool_runtime_snapshot_hash(
    run_id: str,
    runtimes: tuple[ToolRuntime, ...],
    owner_type: str,
    ceiling: tuple[bool, NetworkEgressPolicy | None] | None = None,
) -> str:
    payload = {
        "run_id": str(run_id or ""),
        "owner_type": str(owner_type or ""),
        "tools": [
            {
                "name": runtime.model_spec.name,
                "schema_hash": runtime.model_spec.schema_hash,
                "available": runtime.availability.available,
                "model_visible": runtime.exposure.model_visible,
            }
            for runtime in runtimes
        ],
    }
    if ceiling is not None:
        enabled, policy = ceiling
        if not enabled or (policy is not None and policy.restricts):
            payload["owner_network_ceiling"] = [enabled, policy.to_record() if policy is not None else None]
    return (
        "sha256:"
        + hashlib.sha256(
            hot_json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                compact=True,
            ).encode("utf-8")
        ).hexdigest()
    )


# LLM: 上下文不进入模型参数或共享工具实例；权威回调只留宿主，读取快照仅向明确支持协议的插件逐次运输。
# 类用途: 传递同一调用的快照、取消、精确权限复查、文件范围与公开权限事实，不运输宿主配置正文。
@dataclass(frozen=True)
class ToolInvocationContext:
    host_output_redaction: object | None = field(default=None, kw_only=True, repr=False, compare=False)
    credential_use: object | None = field(default=None, kw_only=True, repr=False, compare=False)
    runtime_snapshot: ToolRuntimeSnapshot
    cancellation_token: object | None = None
    execution_authority_check: Callable[[], None] | None = field(default=None, repr=False, compare=False)
    workspace_read_context: WorkspaceReadContext | None = None
    workspace_write_context: WorkspaceWriteContext | None = None
    # 宿主实际调用边界的窄只读投影；只能说明网络/Shell，不是执行授权或模型输入。
    execution_permission_context: Mapping[str, object] | None = field(default=None, repr=False, compare=False)
    # 仅原执行器注入的只读内部派发器，不进入模型参数或共享handler。
    tool_dispatch: object | None = field(default=None, repr=False, compare=False)
    human_approval_check: Callable[[], None] | None = field(default=None, repr=False, compare=False)
    pending_input_probe: Callable[[], bool] | None = field(default=None, repr=False, compare=False)
    exact_process_state_only: bool = field(default=False, repr=False, compare=False)


@dataclass
class ToolSearchHit:
    name: str
    score: float
    reasons: list[str]


class BaseToolSearchProvider:
    name = "base"

    def search(self, query: str, specs: list[ToolModelSpec], limit: int) -> list[ToolSearchHit]:
        raise NotImplementedError


class KeywordToolSearchProvider(BaseToolSearchProvider):
    name = "keyword"

    def search(self, query: str, specs: list[ToolModelSpec], limit: int) -> list[ToolSearchHit]:
        tokens = _tokenize(query)
        hits: list[ToolSearchHit] = []
        for spec in specs:
            score, reasons = _score_keyword_spec(spec, tokens)
            if score > 0:
                hits.append(ToolSearchHit(name=spec.name, score=score, reasons=reasons[:3]))
        hits.sort(key=lambda item: (-item.score, item.name))
        return hits[:limit]


class VectorToolSearchProvider(BaseToolSearchProvider):
    name = "vector"

    def __init__(
        self,
        enabled: bool = False,
        embedder: EmbeddingProvider | None = None,
        *,
        min_score: float = 0.15,
    ):
        self.enabled = enabled
        self.embedder = embedder
        self.min_score = float(min_score)
        self._document_key: tuple[str, ...] = ()
        self._document_vectors: list[list[float]] = []
        self.last_error = ""

    def search(self, query: str, specs: list[ToolModelSpec], limit: int) -> list[ToolSearchHit]:
        if not self.enabled or self.embedder is None or not query.strip() or not specs:
            return []
        documents = tuple(_tool_semantic_document(spec) for spec in specs)
        try:
            hits = self._semantic_search(query, specs, documents)
        except Exception as exc:
            # Semantic retrieval is additive: an endpoint outage falls back to
            # keyword results, but the status remains machine-visible.
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []
        self.last_error = ""
        return hits[:limit]

    # LLM: 查询与工具说明的嵌入请求都按“工具检索”计入进程用量（S7，retrieval.embedding_usage）；失败照原样抛给 search 降级。
    # 函数用途: 用嵌入向量给工具排序。
    @counted_as("tool_retrieval")
    def _semantic_search(
        self,
        query: str,
        specs: list[ToolModelSpec],
        documents: tuple[str, ...],
    ) -> list[ToolSearchHit]:
        self._ensure_document_vectors(documents)
        with embedding_input_type("query"):
            query_vectors = self.embedder.embed([query])
        if len(query_vectors) != 1:
            raise ValueError("tool query embedding count mismatch")
        return _semantic_tool_hits(
            specs,
            query_vectors[0],
            self._document_vectors,
            min_score=self.min_score,
        )

    # LLM: 工具说明是候选文档而非用户查询；MiniMax 需按 db 编码，S7 的外层 tool_retrieval 计数仍保持不变。
    # 函数用途: 当工具说明集合变化时，按文档用途刷新其内存向量。
    def _ensure_document_vectors(self, documents: tuple[str, ...]) -> None:
        if documents == self._document_key:
            return
        with embedding_input_type("db"):
            vectors = self.embedder.embed(list(documents))
        if len(vectors) != len(documents):
            raise ValueError(
                f"tool document embedding count mismatch expected={len(documents)} got={len(vectors)}"
            )
        self._document_key = documents
        self._document_vectors = vectors

    def status(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "configured": self.embedder is not None,
            "ready": bool(self.enabled and self.embedder is not None and not self.last_error),
            "provider": type(self.embedder).__name__ if self.embedder is not None else "",
            "last_error": self.last_error,
        }


class HybridToolRetriever:
    def __init__(self, providers: list[BaseToolSearchProvider]):
        self.providers = providers

    def search(self, query: str, specs: list[ToolModelSpec], limit: int) -> list[ToolSearchHit]:
        merged: dict[str, ToolSearchHit] = {}
        for provider in self.providers:
            for hit in provider.search(query, specs, limit):
                _merge_tool_hit(merged, provider.name, hit)
        ranked = sorted(merged.values(), key=lambda item: (-item.score, item.name))
        return ranked[:limit]

    def status(self) -> dict[str, Any]:
        providers: dict[str, Any] = {}
        for provider in self.providers:
            status = getattr(provider, "status", None)
            providers[provider.name] = status() if callable(status) else {"enabled": True}
        return {"mode": "hybrid", "providers": providers}


# LLM: 普通 handler 实现 execute；Registry 只调用 execute_scoped，默认委托是基类适配而非第二条执行链。
# 类用途: 定义工具执行、无副作用就绪检查和请求上下文调用三个稳定底层合同。
class BaseTool:
    model_spec: ToolModelSpec
    runtime_policy: ToolRuntimePolicy

    # LLM: 该 hook 只校验规范化后的完整调用形状，必须纯函数式、无网络/文件/状态副作用；
    # 返回失败会在 operation claim 和 handler 之前终止。业务状态、权限和结果判定不得塞进这里。
    # 函数用途: 让平面 JSON Schema 无法表达的条件必填、互斥参数在真正执行前报清楚。
    def validate_invocation(
        self,
        params: dict[str, Any],
        context: ToolInvocationContext,
    ) -> ToolHandlerOutcome | None:
        _ = (params, context)
        return None

    # LLM: 默认就绪避免为几十个纯本地工具写空检查；可选后端工具按结构化配置覆盖。
    # 函数用途: 返回不触发网络、进程或业务写入的当前就绪状态。
    def availability(self) -> ToolAvailability:
        return ToolAvailability.ready()

    # LLM: 审批前/批准后执行前复核的可选入口：默认 None 表示"不复核、沿用冻结快照"，因为内置工具的 availability 可能做进程或文件 I/O，不能每次调用都跑；
    # 只有以进程/激活事实为依据、无业务副作用的代理工具才覆盖，不可用时给出具体 error_code 供执行器放进 reported_error_code。
    # 函数用途: 让插件与 MCP 代理在快照冻结后再次报告是否还能执行，其它工具返回 None。
    def precheck_availability(self) -> ToolAvailability | None:
        return None

    # LLM: 只有可信 handler 实现才可声明操作持久化身份映射（如业务域按 action 映射原叶名）；模型输入不得覆盖身份。
    # 函数用途: 返回本次调用用于副作用账本与幂等命名空间的规范身份。
    def operation_identity_for(self, arguments: dict[str, Any]) -> str:
        _ = arguments
        return self.model_spec.name

    # LLM: 只有需要请求快照的工具覆盖本方法；其余 handler 由这个唯一受权入口委托 execute。
    # 函数用途: 在统一调用入口传递请求快照，同时向后兼容现有工具实现。
    def execute_scoped(
        self,
        params: dict[str, Any],
        context: ToolInvocationContext,
    ) -> ToolHandlerOutcome:
        _ = context
        return self.execute(params)

    # LLM: business 幂等键必须来自可信运行事实和结构化参数，默认空值会让 business 工具执行前失败关闭。
    # 函数用途: 为跨调用仍代表同一外部动作的工具生成稳定业务身份。
    def business_idempotency_key(self, params: dict[str, Any]) -> str:
        _ = params
        return ""

    # LLM: 默认没有目标系统核对能力；绝不能因“看起来像成功”而把 unknown 改成可重试。
    # 函数用途: 允许少数能查询目标系统的工具在未知结果后提供结构化核对结论。
    def reconcile_operation(
        self,
        params: dict[str, Any],
        context: ToolOperationReconciliationContext,
    ) -> ToolOperationReconciliation:
        _ = (params, context)
        return ToolOperationReconciliation()

    # LLM: This best-effort hook runs only after an authoritative terminal settlement or replay.
    # It may discard private recovery material but cannot revise operation/result authority.
    # 函数用途: 让少数工具在操作账本已落终态后回收临时恢复状态；默认无需处理。
    def on_operation_settled(
        self,
        params: dict[str, Any],
        context: ToolOperationSettlementContext,
    ) -> None:
        _ = (params, context)

    # LLM: 只有执行写根不在 resource_scopes 参数里的工具覆盖本方法；默认无额外写根。
    # 函数用途: 结构化声明执行写根（已解析的绝对路径字符串元组），operation lock
    # 与写边界校验共用同一提取器（seq 253 #5 单一权威——不按工具名/内部参数名
    # 特判，特判覆盖不了 apply_patch 的 patch 文本目标与 controlled_exec 的
    # grant.path_scope 这类写根不在参数里的工具）。
    def effective_write_roots(
        self,
        arguments: dict[str, Any],
        write_boundary: dict[str, Any] | None,
        workspace_root: Path,
    ) -> tuple[str, ...]:
        _ = (arguments, write_boundary, workspace_root)
        return ()

    # LLM: 只有运行期才能确定资源目标（cancel 的 root 子树展开/status 过滤、
    # dispatch 的自动选池、audit 的当前 Audit）的工具覆盖本方法；默认无运行期资源。
    # 函数用途: 结构化声明 claim 前要补锁的资源 scope（逻辑域文本串元组），
    # executor 在 claim 前调用并合并（seq 266 #3 协议，BaseTool 正式默认——
    # 不做 getattr 半协议）。hook 内部解析失败必须自己保守锁稳定域（绝不空锁）；
    # 能抛异常 = hook 实现缺陷，由 executor fail-closed 拒绝执行（seq 269 #3）。
    def effective_resource_scopes(
        self,
        arguments: dict[str, Any],
        write_boundary: dict[str, Any] | None,
        workspace_root: Path,
    ) -> tuple[str, ...]:
        _ = (arguments, write_boundary, workspace_root)
        return ()

    def execute(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        raise NotImplementedError


def _truncate_rendered_tool_entry(text: str, *, max_chars: int, label: str) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    return text[:max_chars].rstrip() + f"\n  ... 已按 {label} 截断"


# 通用中文二字仍可精确命中声明的名称/关键词/类别，但不能靠散落在说明里的日常话加分。
CHINESE_LOW_SIGNAL_TOKENS = frozenset({
    "你好", "回复", "收到", "使用", "可以", "当前", "需要", "支持", "或者", "如果", "返回", "提供",
    "一个", "查看", "设置", "管理", "创建", "工作", "进行", "处理", "结果", "信息",
})

# 英文高频停用词只在精确全名、结构化类别或显式关键词命中时计分，不参与描述与子串重叠。
_english_stopwords: frozenset[str] = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "can", "do",
    "for", "from", "has", "have", "how", "if", "in", "into", "is", "it",
    "its", "my", "no", "not", "of", "on", "or", "our", "so", "that",
    "the", "their", "then", "there", "these", "they", "this", "to", "up",
    "use", "using", "was", "we", "what", "when", "where", "which", "who",
    "will", "with", "you", "your",
})


# LLM: 保留原名称/关键词分词及首次出现顺序；中文弱信号是否计分在统一 scorer 决定。
# 函数用途: 把查询分成去重的词和中文滑窗词，不按业务领域硬路由。
def _tokenize(text: str) -> list[str]:

    lowered = (text or "").lower()
    # [^\W\u4e00-\u9fff]+ = \u4efb\u610f\u811a\u672c\u8bcd\u5b57\u7b26(\u9664 CJK)\u2192 \u975e\u4e2d\u82f1\u8bed\u8a00\u4e0d\u518d\u96f6 token(\u5ba1\u8ba1 #7);CJK \u4ecd\u5355\u5217\u8d70 subtoken
    tokens = re.findall(r"[^\W\u4e00-\u9fff]+|[\u4e00-\u9fff]+", lowered)
    expanded: list[str] = []
    for token in tokens:
        expanded.append(token)
        expanded.extend(_chinese_subtokens(token))
    seen: set[str] = set()
    unique: list[str] = []
    for token in expanded:
        if token not in seen:
            seen.add(token)
            unique.append(token)
    return unique


def _score_keyword_spec(spec: ToolModelSpec, tokens: list[str]) -> tuple[float, list[str]]:
    haystacks = _keyword_haystacks(spec)
    exact_keywords = frozenset(str(word).strip().lower() for word in spec.keywords if str(word).strip())
    score = 0.0
    reasons: list[str] = []
    for token in tokens:
        token_score, token_reasons = _score_keyword_token(token, haystacks, exact_keywords=exact_keywords)
        score += token_score
        reasons.extend(token_reasons[:1])
    return score, reasons


def _merge_tool_hit(
    merged: dict[str, ToolSearchHit],
    provider_name: str,
    hit: ToolSearchHit,
) -> None:
    existing = merged.get(hit.name)
    provider_reason = f"{provider_name} 召回"
    if existing is None:
        merged[hit.name] = ToolSearchHit(
            name=hit.name,
            score=hit.score,
            reasons=[provider_reason, *hit.reasons][:4],
        )
        return
    existing.score += hit.score
    _append_unique_reasons(existing.reasons, [provider_reason, *hit.reasons])


def _append_unique_reasons(target: list[str], reasons: list[str]) -> None:
    for reason in reasons:
        if reason not in target:
            target.append(reason)
    del target[4:]


# LLM: 默认收起工具在目录索引里只露出 deferred_summary，模型会照着它搜，所以它并进用途场景一起计分；没有用途句的工具
#   检索文本逐字不变。只读，不改排序规则；改字段要同步 test_tool_default_deferral 的检索用例。
# 函数用途: 把一个工具可被关键词检索命中的各段文字整理成小写文本。
def _keyword_haystacks(spec: ToolModelSpec) -> dict[str, str]:
    use_cases = (*spec.use_cases, spec.hints.deferred_summary) if spec.hints.deferred_summary else spec.use_cases
    return {
        "name": spec.name.lower(),
        "description": spec.description.lower(),
        "category": spec.category.lower(),
        "keywords": " ".join(spec.keywords).lower(),
        "use_cases": " ".join(use_cases).lower(),
    }


# LLM: 语义检索文档只在工具声明了收起用途句时多一行 summary，其它工具的文档逐字不变，向量缓存不会因此整体失效。只读。
# 函数用途: 把一个工具的名字、说明、用途和关键词拼成语义检索要嵌入的文档。
def _tool_semantic_document(spec: ToolModelSpec) -> str:
    lines = (
        f"name: {spec.name}",
        f"category: {spec.category}",
        f"description: {spec.description}",
        "use cases: " + " | ".join(spec.use_cases),
        "avoid when: " + " | ".join(spec.avoid_when),
        "keywords: " + " | ".join(spec.keywords),
    )
    summary = spec.hints.deferred_summary
    return "\n".join((*lines, f"summary: {summary}") if summary else lines)


def _semantic_tool_hits(
    specs: list[ToolModelSpec],
    query_vector: list[float],
    document_vectors: list[list[float]],
    *,
    min_score: float,
) -> list[ToolSearchHit]:
    hits: list[ToolSearchHit] = []
    for spec, vector in zip(specs, document_vectors, strict=True):
        score = cosine(query_vector, vector)
        if score < min_score:
            continue
        hits.append(
            ToolSearchHit(
                name=spec.name,
                score=score * 8.0,
                reasons=[f"语义相似度 {score:.3f}"],
            )
        )
    return sorted(hits, key=lambda item: (-item.score, item.name))


# LLM: 通用二字不能仅靠描述得分；名称、显式 keywords 和类别权重不变，非通用中文二字用途命中只计0.25。
# 函数用途: 统一工具检索的精确声明信号与低权重用途描述得分。
def _score_keyword_token(
    token: str,
    haystacks: dict[str, str],
    *,
    exact_keywords: frozenset[str] = frozenset(),
) -> tuple[float, list[str]]:
    score = 0.0
    reasons: list[str] = []
    is_stopword = token in _english_stopwords
    checks = [
        ("name", 6.0, f"命中工具名'{token}'"),
        ("keywords", 4.0, f"命中关键词'{token}'"),
        ("category", 2.5, f"命中类别'{token}'"),
    ]
    for key, weight, reason in checks:
        if is_stopword:
            if key == "keywords":
                matched = token in exact_keywords if exact_keywords else token == haystacks[key]
            else:
                matched = token == haystacks[key]
        else:
            matched = _keyword_token_matches(token, haystacks[key])
        if matched:
            score += weight
            reasons.append(reason)
    if not is_stopword and token not in CHINESE_LOW_SIGNAL_TOKENS and (
        _keyword_token_matches(token, haystacks["description"]) or _keyword_token_matches(token, haystacks["use_cases"])
    ):
        score += 0.25 if re.fullmatch(r"[\u4e00-\u9fff]{2}", token) else 1.5
        reasons.append(f"命中用途描述'{token}'")
    return score, reasons


def _keyword_token_matches(token: str, haystack: str) -> bool:
    """Do not let short ASCII extensions match arbitrary name substrings."""
    if re.fullmatch(r"[a-z0-9]{1,2}", token):
        return token in re.findall(r"[a-z0-9]+", haystack)
    return token in haystack


# LLM: 滑窗词保留以支持显式关键词匹配，通用词不在分词阶段删除，弱描述分由 scorer 抑制。
# 函数用途: 生成中文二至四字子词，非中文不扩展。
def _chinese_subtokens(token: str) -> list[str]:
    if not re.fullmatch(r"[\u4e00-\u9fff]+", token):
        return []
    return [
        token[idx : idx + size]
        for size in range(2, min(4, len(token)) + 1)
        for idx in range(0, len(token) - size + 1)
    ]
