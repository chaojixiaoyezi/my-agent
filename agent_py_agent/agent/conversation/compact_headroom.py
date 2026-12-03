"""按同一冻结请求的实际原生展示裁决 Compact 工具余量。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from typing import Literal

from .compact_calibration import CompactRequestCalibration, calibrated_compact_request_tokens


@dataclass(frozen=True)
class MeasuredTable:
    names: tuple[str, ...]
    raw_tokens: int
    calibrated_tokens: int
    wire_digest: str
    material: object = field(repr=False)


@dataclass(frozen=True)
class HeadroomDecision:
    chosen: MeasuredTable
    status: Literal["healthy", "best_effort", "over_ceiling", "unverified"]
    baseline_names: tuple[str, ...]
    cold_prefix: tuple[str, ...] = ()
    complete: bool = False
    baseline_scope_key: str = ""
    tested_wire_digests: tuple[str, ...] = ()


def admit_compact_headroom(
    baseline: MeasuredTable, *, recovery_target: int, ceiling: int,
    cold_order: Callable[[], Iterable[str]], measure: Callable[[tuple[str, ...]], MeasuredTable | None],
) -> HeadroomDecision:
    """健康直接复用原表。压力下逐个移出冷项，以真实完整请求的大小择优。"""
    if not baseline.wire_digest:
        return HeadroomDecision(baseline, "unverified", baseline.names)
    if baseline.calibrated_tokens <= recovery_target and baseline.calibrated_tokens < ceiling:
        return HeadroomDecision(baseline, "healthy", baseline.names)
    best = baseline
    eligible = frozenset(baseline.names)
    removed: list[str] = []
    removed_names: set[str] = set()
    complete = True
    wire_digests = [baseline.wire_digest]
    for name in cold_order():
        if name not in eligible or name in removed_names:
            continue
        removed.append(name)
        removed_names.add(name)
        names = tuple(item for item in baseline.names if item not in removed_names)
        candidate = measure(names)
        if (candidate is None or candidate.names != names or not candidate.wire_digest
                or candidate.wire_digest == baseline.wire_digest):
            complete = False
            continue
        wire_digests.append(candidate.wire_digest)
        if candidate.calibrated_tokens < best.calibrated_tokens:
            best = candidate
        if candidate.calibrated_tokens <= recovery_target and candidate.calibrated_tokens < ceiling:
            return HeadroomDecision(candidate, "healthy", baseline.names, tuple(removed))
    status = "best_effort" if best.calibrated_tokens < ceiling else "over_ceiling"
    return HeadroomDecision(best, status, baseline.names, tuple(removed), complete=complete,
                            tested_wire_digests=tuple(wire_digests))


@dataclass(frozen=True)
class EmptyFloor:
    raw_fixed: int
    wire_digest: str
    additive_lower_bound_proven: bool
    surface_key: str = ""


@dataclass(frozen=True)
class FloorProof:
    lower_bound: int
    ceiling: int
    surface_key: str
    floor_wire_digest: str


def prove_fixed_floor(
    decision: HeadroomDecision, *, ceiling: int,
    measure_empty: Callable[[tuple[str, ...]], EmptyFloor | None],
    calibration: CompactRequestCalibration | None = None,
) -> FloorProof | None:
    """在失败路径核每种可达表的固定下界，覆盖折算在观测点的跳变。"""
    if decision.status != "over_ceiling" or not decision.complete:
        return None
    removed: set[str] = set()
    best: FloorProof | None = None
    for index, demotion in enumerate((None, *decision.cold_prefix)):
        if demotion is not None:
            removed.add(demotion)
        floor = measure_empty(tuple(name for name in decision.baseline_names if name not in removed))
        if (floor is None or not floor.additive_lower_bound_proven or floor.raw_fixed < 0
                or not floor.wire_digest or not floor.surface_key
                or (decision.tested_wire_digests and floor.wire_digest != decision.tested_wire_digests[index])
                or (best is not None and floor.surface_key != best.surface_key)):
            return None
        lower_bound = calibrated_compact_request_tokens(floor.raw_fixed, calibration)
        if calibration is not None and calibration.raw_estimated_tokens >= floor.raw_fixed:
            lower_bound = min(lower_bound, calibrated_compact_request_tokens(
                calibration.raw_estimated_tokens, calibration,
            ))
        if lower_bound < ceiling:
            return None
        if best is None or lower_bound < best.lower_bound:
            best = FloorProof(lower_bound, ceiling, floor.surface_key, floor.wire_digest)
    return best


def projected_empty_floor(projection, surface_key: str) -> EmptyFloor | None:
    if (projection is None or projection.wire_view is None or projection.fixed_tool_tokens is None):
        return None
    return EmptyFloor(projection.fixed_tool_tokens, projection.wire_view.tools_digest, True, surface_key)


def exposure_revision(thread: object) -> str:
    """对同一线程已呈现、发现和 pin 事实做 CAS。只读当前线程记录。"""
    metadata = getattr(thread, "metadata", None) or {}
    epoch = metadata.get("discovery_exposure_epoch")
    if type(epoch) is int and epoch > 0:
        discovery = epoch
    else:
        # 老线程尚未经过正式发现写口，第一次提交按已有字段比较。
        revisions = metadata.get("discovered_tool_revisions", {})
        discovery = (metadata.get("discovered_tool_history", ()),
                     tuple(sorted(revisions.items())) if isinstance(revisions, dict) else ())
    value = (
        getattr(thread, "loaded_tool_names", ()), discovery,
        metadata.get("pending_discovered_tools", ()), metadata.get("pinned_tool_names", ()),
        metadata.get("user_activity_generation", 0),
    )
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, default=str,
                                     separators=(",", ":")).encode()).hexdigest()


def fixed_floor_surface_key(thread: object, scope_key: str, calibration: CompactRequestCalibration | None) -> str:
    if not scope_key:
        return ""
    value = (getattr(thread, "compact_generation", 0), exposure_revision(thread), scope_key,
             asdict(calibration) if calibration is not None else None)
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class CompactSurfaceCAS:
    generation: int
    baseline_names: tuple[str, ...]
    chosen_names: tuple[str, ...]
    exposure_revision: str
    scope_key: str
    chosen_wire_digest: str
    still_current: Callable[[], bool] | None = field(default=None, repr=False, compare=False)
