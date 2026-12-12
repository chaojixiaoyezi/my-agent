
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .models import GateDecision, GateFinding

# Fields that MUST survive compaction
REQUIRED_COMPACT_FIELDS = frozenset({
    "contract",
    "approval_refs",
    "artifact_refs",
    "recovery_packet",
    "task_id",
    "run_id",
    "pending_actions",
    "failed_actions",
})


@dataclass(frozen=True)
class CompactionGateFacts:
    """Facts needed for pre-compact and post-compact state checks."""

    task_id: str = ""
    run_id: str = ""
    pre_compact_state: dict[str, Any] = field(default_factory=dict)
    post_compact_state: dict[str, Any] = field(default_factory=dict)
    phase: str = "pre_compact"


def evaluate_compaction_gate(facts: CompactionGateFacts) -> GateDecision:
    if facts.phase == "pre_compact":
        return _pre_compact_check(facts)
    return _post_compact_check(facts)


def _pre_compact_check(facts: CompactionGateFacts) -> GateDecision:
    state = facts.pre_compact_state
    findings: list[GateFinding] = []
    for field in sorted(REQUIRED_COMPACT_FIELDS):
        if field not in state or state[field] is None:
            findings.append(GateFinding(
                f"COMPACT_MISSING_{field.upper()}", "P0",
                f"Required field '{field}' missing before compaction",
                {"field": field},
            ))
            continue
        if field == "pending_actions" and isinstance(state[field], (list, tuple, dict)) and len(state[field]) == 0:
            findings.append(GateFinding(
                f"COMPACT_EMPTY_{field.upper()}", "P1",
                f"Required field '{field}' is empty before compaction",
                {"field": field},
            ))
    if findings:
        return GateDecision(
            "compaction_gate", "DENY", False,
            tuple(findings), "repair_missing_fields",
            {"phase": "pre_compact", "missing_count": len(findings)},
        )
    return GateDecision.allow("compaction_gate", evidence={
        "phase": "pre_compact",
        "preserved_fields": sorted(REQUIRED_COMPACT_FIELDS),
    })


def _post_compact_check(facts: CompactionGateFacts) -> GateDecision:
    pre = facts.pre_compact_state
    post = facts.post_compact_state
    findings: list[GateFinding] = []

    # Check that key refs survived
    for field in sorted(REQUIRED_COMPACT_FIELDS):
        pre_val = pre.get(field) if isinstance(pre, dict) else None
        post_val = post.get(field) if isinstance(post, dict) else None
        if pre_val is not None and post_val is None:
            findings.append(GateFinding(
                f"COMPACT_LOST_{field.upper()}", "P0",
                f"Field '{field}' was present before compaction but lost after",
                {"field": field},
            ))
            continue
        if (
            field in ("pending_actions", "artifact_refs")
            and isinstance(pre_val, (list, tuple, dict))
            and len(pre_val) > 0
            and isinstance(post_val, (list, tuple, dict))
            and len(post_val) == 0
        ):
            findings.append(GateFinding(
                f"COMPACT_EMPTY_{field.upper()}",
                "P0",
                f"Field '{field}' had entries before compaction but is empty after",
                {"field": field},
            ))

    if findings:
        return GateDecision(
            "compaction_gate", "DENY", False,
            tuple(findings), "repair_compaction_state",
            {"phase": "post_compact", "lost_count": len(findings)},
        )
    return GateDecision.allow("compaction_gate", evidence={
        "phase": "post_compact",
        "state_preserved": True,
    })


__all__ = [
    "CompactionGateFacts",
    "REQUIRED_COMPACT_FIELDS",
    "evaluate_compaction_gate",
]
