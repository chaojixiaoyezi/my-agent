from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ..tooling.tool_search_state import ordered_tool_names
from .compact_guard import ConversationCompactError

DISCOVERY_PINNED_TOOLS_KEY = "pinned_tool_names"
DISCOVERY_HISTORY_KEY = "discovered_tool_history"
DISCOVERY_REVISIONS_KEY = "discovered_tool_revisions"
COMPACT_CAPACITY_EXHAUSTION_KEY = "compact_capacity_exhaustion"

VALID_COMPACT_TOOL_DISPOSITIONS = frozenset({
    "preserved",
    "recovered",
    "target_unreachable",
    "unmeasurable",
    "over_ceiling",
})


class CompactToolStateConflictError(ConversationCompactError):
    """Raised under thread CAS lock when tool/surface state changed before durable commit."""

    def __init__(self, message: str, *, reason: str = "tool_state_changed") -> None:
        super().__init__(message, code="COMPACT_SOURCE_CHANGED")
        self.reason = str(reason)


@dataclass(frozen=True)
class CompactToolPlan:
    """Measured Block-1 headroom plan returned by :func:`plan_compact_tool_headroom`."""

    baseline_loaded_tool_names: tuple[str, ...]
    loaded_tool_names: tuple[str, ...]
    tokens: int
    projection: object | None
    removed_tool_names: tuple[str, ...] = ()
    disposition: str = "preserved"
    measurements: int = 0


@dataclass(frozen=True)
class CompactToolState:
    """Tool/surface CAS snapshot frozen outside locks prior to durable compact commit."""

    compact_generation: int
    runtime_surface_fingerprint: str
    loaded_tool_names: tuple[str, ...]
    pinned_tool_names: frozenset[str]
    relevant_history_revisions: tuple[tuple[str, int], ...]
    relevant_history_order: tuple[str, ...]


def _metadata_dict(thread: object) -> dict[str, Any]:
    raw = getattr(thread, "metadata", None)
    return dict(raw) if isinstance(raw, Mapping) else {}


def _valid_projection_proof(projection: object | None, expected_names: tuple[str, ...]) -> bool:
    if projection is None:
        return False
    if hasattr(projection, "effective_loaded_tool_names_applied"):
        if projection.effective_loaded_tool_names_applied is not True:
            return False
    if hasattr(projection, "admitted_loaded_tool_names"):
        admitted = projection.admitted_loaded_tool_names
        if admitted is not None and tuple(admitted) != expected_names:
            return False
    if hasattr(projection, "applied_loaded_tool_names"):
        applied = projection.applied_loaded_tool_names
        if applied is not None and tuple(applied) != expected_names:
            return False
    return True


def plan_compact_tool_headroom(
    baseline: tuple[str, ...],
    *,
    baseline_tokens: int,
    baseline_projection: object | None,
    target_tokens: int,
    input_ceiling_tokens: int | None,
    measure: Callable[[tuple[str, ...]], tuple[int, object | None] | None],
    cold_tool_names: tuple[str, ...] = (),
    protected_tool_names: frozenset[str] = frozenset(),
    interrupt_check: Callable[[], None] | None = None,
) -> CompactToolPlan:
    """Decide whether to preserve the native Block-1 tool table or evict cold deferrable tools.

    Preserves ``baseline`` byte-for-byte and in exact order whenever ``baseline_tokens <= target_tokens``
    and ``baseline_tokens < input_ceiling_tokens`` (or ``input_ceiling_tokens is None``).
    Only when that healthy condition is breached does it step cold-to-hot through
    ``cold_tool_names`` (skipping ``protected_tool_names``), re-measuring the full request after
    each eviction including across non-monotone calibration knees.
    """
    if interrupt_check is not None:
        interrupt_check()

    base_names = ordered_tool_names(baseline)

    def _fits_ceiling(tokens: int) -> bool:
        return input_ceiling_tokens is None or tokens < input_ceiling_tokens

    def _healthy(tokens: int) -> bool:
        return tokens <= target_tokens and _fits_ceiling(tokens)

    if _healthy(baseline_tokens):
        return CompactToolPlan(
            baseline_loaded_tool_names=base_names,
            loaded_tool_names=base_names,
            tokens=baseline_tokens,
            projection=baseline_projection,
            removed_tool_names=(),
            disposition="preserved",
            measurements=0,
        )

    protected = frozenset(ordered_tool_names(protected_tool_names))
    base_set = set(base_names)
    evictable = [
        name for name in ordered_tool_names(cold_tool_names)
        if name in base_set and name not in protected
    ]

    measurements = 0
    saw_unmeasurable = False
    best_tokens = baseline_tokens
    best_names = base_names
    best_projection = baseline_projection
    best_removed: tuple[str, ...] = ()

    for count in range(1, len(evictable) + 1):
        if interrupt_check is not None:
            interrupt_check()
        removed = tuple(evictable[:count])
        removed_set = set(removed)
        candidate = tuple(name for name in base_names if name not in removed_set)
        measurements += 1
        measured = measure(candidate)
        if measured is None:
            saw_unmeasurable = True
            continue
        cand_tokens, cand_projection = measured
        if not _valid_projection_proof(cand_projection, candidate):
            saw_unmeasurable = True
            continue
        if _healthy(cand_tokens):
            return CompactToolPlan(
                baseline_loaded_tool_names=base_names,
                loaded_tool_names=candidate,
                tokens=cand_tokens,
                projection=cand_projection,
                removed_tool_names=removed,
                disposition="recovered",
                measurements=measurements,
            )
        # Prefer any valid candidate strictly reducing tokens (preferring fewer removals on ties),
        # even if target_tokens remains unreachable, so over-ceiling requests can recover under ceiling.
        if cand_tokens < best_tokens:
            best_tokens = cand_tokens
            best_names = candidate
            best_projection = cand_projection
            best_removed = removed

    if saw_unmeasurable:
        disposition = "unmeasurable"
    elif not _fits_ceiling(best_tokens):
        disposition = "over_ceiling"
    else:
        disposition = "target_unreachable"

    return CompactToolPlan(
        baseline_loaded_tool_names=base_names,
        loaded_tool_names=best_names,
        tokens=best_tokens,
        projection=best_projection,
        removed_tool_names=best_removed,
        disposition=disposition,
        measurements=measurements,
    )


def freeze_compact_tool_state(
    thread: object,
    *,
    runtime_surface_fingerprint: str,
    retained_used_tool_names: Iterable[str] = (),
    held_tool_names: Iterable[str] = (),
) -> CompactToolState:
    """Freeze thread/runtime tool state before planning/summarizing outside thread locks."""
    metadata = _metadata_dict(thread)
    loaded = ordered_tool_names(getattr(thread, "loaded_tool_names", ()) or ())
    raw_pins = metadata.get(DISCOVERY_PINNED_TOOLS_KEY, ())
    pins = frozenset(ordered_tool_names(raw_pins if isinstance(raw_pins, Iterable) and not isinstance(raw_pins, (str, bytes)) else ()))
    retained = ordered_tool_names(retained_used_tool_names)
    held = ordered_tool_names(held_tool_names)
    relevant = frozenset((*loaded, *pins, *retained, *held))

    raw_history = metadata.get(DISCOVERY_HISTORY_KEY, ())
    history = ordered_tool_names(raw_history if isinstance(raw_history, Iterable) and not isinstance(raw_history, (str, bytes)) else ())
    raw_revisions = metadata.get(DISCOVERY_REVISIONS_KEY)
    revisions: dict[str, int] = {}
    if isinstance(raw_revisions, Mapping):
        for k, v in raw_revisions.items():
            if isinstance(k, str) and isinstance(v, int):
                revisions[k] = v

    relevant_order = tuple(name for name in history if name in relevant)
    relevant_revs = tuple(
        sorted((name, revisions[name]) for name in relevant if name in revisions)
    )
    generation = int(getattr(thread, "compact_generation", 0) or 0)
    return CompactToolState(
        compact_generation=generation,
        runtime_surface_fingerprint=str(runtime_surface_fingerprint or ""),
        loaded_tool_names=loaded,
        pinned_tool_names=pins,
        relevant_history_revisions=relevant_revs,
        relevant_history_order=relevant_order,
    )


def assert_compact_tool_state(
    current_thread: object,
    expected: CompactToolState,
    *,
    current_runtime_surface_fingerprint: str,
) -> None:
    """Verify under CAS lock that no conflicting tool/surface change invalidated the plan.

    Allows brand-new pure pending-only discoveries (not in ``loaded_tool_names``, not pinned,
    and not rediscovering a relevant/loaded tool) to survive cleanly into ``pending_discovered_tools``.
    """
    current_generation = int(getattr(current_thread, "compact_generation", 0) or 0)
    if current_generation != expected.compact_generation:
        raise CompactToolStateConflictError(
            f"compact_generation changed before commit ({expected.compact_generation} -> {current_generation})",
            reason="compact_generation_changed",
        )
    if str(current_runtime_surface_fingerprint or "") != expected.runtime_surface_fingerprint:
        raise CompactToolStateConflictError(
            "runtime tool/prompt surface changed before compact commit",
            reason="runtime_surface_changed",
        )

    current_loaded = ordered_tool_names(getattr(current_thread, "loaded_tool_names", ()) or ())
    if current_loaded != expected.loaded_tool_names:
        raise CompactToolStateConflictError(
            "native loaded_tool_names changed concurrently during compact",
            reason="native_loaded_tools_changed",
        )

    metadata = _metadata_dict(current_thread)
    raw_pins = metadata.get(DISCOVERY_PINNED_TOOLS_KEY, ())
    current_pins = frozenset(
        ordered_tool_names(raw_pins if isinstance(raw_pins, Iterable) and not isinstance(raw_pins, (str, bytes)) else ())
    )
    if current_pins != expected.pinned_tool_names:
        raise CompactToolStateConflictError(
            "pinned_tool_names changed concurrently during compact",
            reason="pinned_tools_changed",
        )

    # Check revisions and relative recency of relevant tools (loaded + pinned + held/retained).
    # Brand-new pure pending discoveries are absent from relevant_names and do not conflict.
    expected_rev_map = dict(expected.relevant_history_revisions)
    relevant_names = frozenset(
        (*expected.loaded_tool_names, *expected.pinned_tool_names, *expected.relevant_history_order, *expected_rev_map.keys())
    )
    raw_revisions = metadata.get(DISCOVERY_REVISIONS_KEY)
    current_revisions: dict[str, int] = {}
    if isinstance(raw_revisions, Mapping):
        for k, v in raw_revisions.items():
            if isinstance(k, str) and isinstance(v, int) and k in relevant_names:
                current_revisions[k] = v
    current_rev_tuple = tuple(sorted(current_revisions.items()))
    if current_rev_tuple != expected.relevant_history_revisions:
        raise CompactToolStateConflictError(
            "relevant tool discovery revision changed concurrently during compact",
            reason="rediscovered_relevant_tool",
        )

    raw_history = metadata.get(DISCOVERY_HISTORY_KEY, ())
    history = ordered_tool_names(raw_history if isinstance(raw_history, Iterable) and not isinstance(raw_history, (str, bytes)) else ())
    current_relevant_order = tuple(name for name in history if name in relevant_names)
    if current_relevant_order != expected.relevant_history_order:
        raise CompactToolStateConflictError(
            "relevant tool discovery order changed concurrently during compact",
            reason="rediscovered_relevant_tool",
        )


def compute_compact_capacity_signature(
    *,
    track: str,
    model_id: str,
    context_window: int,
    recovery_target_tokens: int,
    input_ceiling_tokens: int | None,
    runtime_surface_fingerprint: str,
    loaded_tool_names: Iterable[str],
    pinned_tool_names: Iterable[str],
    protected_tool_names: Iterable[str],
    cold_tool_names: Iterable[str],
    history_revisions: Mapping[str, int] | None,
    source_digest: str,
    calibration_digest: str = "",
    disposition: str = "",
) -> str:
    """Compute a deterministic digest capturing all irreducible compact capacity inputs."""
    loaded = tuple(ordered_tool_names(loaded_tool_names))
    pinned = tuple(sorted(ordered_tool_names(pinned_tool_names)))
    protected = tuple(sorted(ordered_tool_names(protected_tool_names)))
    cold = tuple(ordered_tool_names(cold_tool_names))
    relevant = frozenset((*loaded, *pinned, *protected, *cold))
    revs = sorted(
        (k, int(v))
        for k, v in (history_revisions or {}).items()
        if k in relevant and isinstance(v, int)
    )
    payload = {
        "track": str(track),
        "model_id": str(model_id),
        "context_window": int(context_window),
        "recovery_target_tokens": int(recovery_target_tokens),
        "input_ceiling_tokens": None if input_ceiling_tokens is None else int(input_ceiling_tokens),
        "runtime_surface_fingerprint": str(runtime_surface_fingerprint),
        "loaded_tool_names": loaded,
        "pinned_tool_names": pinned,
        "protected_tool_names": protected,
        "cold_tool_names": cold,
        "revisions": revs,
        "source_digest": str(source_digest),
        "calibration_digest": str(calibration_digest),
        "disposition": str(disposition),
    }
    encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def read_compact_capacity_exhaustion(source: object) -> dict[str, Any] | None:
    """Read stored capacity-exhaustion record from thread metadata or dict mapping."""
    if isinstance(source, Mapping):
        raw = source.get(COMPACT_CAPACITY_EXHAUSTION_KEY)
    else:
        meta = getattr(source, "metadata", None)
        raw = meta.get(COMPACT_CAPACITY_EXHAUSTION_KEY) if isinstance(meta, Mapping) else None
    if not isinstance(raw, Mapping):
        return None
    sig = raw.get("signature")
    disp = raw.get("disposition")
    if not isinstance(sig, str) or not sig or not isinstance(disp, str) or disp not in {"target_unreachable", "over_ceiling"}:
        return None
    return dict(raw)


def build_compact_capacity_exhaustion_record(
    *,
    signature: str,
    disposition: str,
    compact_generation: int,
    tokens: int,
    target_tokens: int,
    input_ceiling_tokens: int | None,
) -> dict[str, Any]:
    return {
        "signature": str(signature),
        "disposition": str(disposition),
        "compact_generation": int(compact_generation),
        "tokens": int(tokens),
        "target_tokens": int(target_tokens),
        "input_ceiling_tokens": None if input_ceiling_tokens is None else int(input_ceiling_tokens),
    }
