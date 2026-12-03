"""冻结一次运行的工具快照和目录投影所需的身份。"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING

from ..common import hot_json
from ..common.fast_dataclass import fast_frozen, slot_setter
from .gates.network_safety import NetworkEgressPolicy

if TYPE_CHECKING:
    from ..tooling.models import ToolModelSpec, ToolRuntime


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


__all__ = ["TOOL_DISCOVERY_ENTRY_NAMES", "ToolRuntimeSnapshot"]
