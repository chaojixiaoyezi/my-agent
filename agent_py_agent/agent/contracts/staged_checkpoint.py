from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from ..common.value_parsing import sequence_strings
from .contract_trace import trace_entry, with_contract_trace
from .delivery_quality_checks import delivery_quality_metric_findings
from .evidence_contract import (
    EvidenceContractRequest,
    claims,
    evaluate_evidence_contract,
    source_refs,
)


def artifact_path(ref: str, task_workspace: Path) -> Path:
    preferred = Path(str(ref or ""))
    path = preferred.resolve(strict=False) if preferred.is_absolute() else (task_workspace / preferred).resolve(strict=False)
    try:
        path.relative_to(task_workspace.resolve(strict=False))
    except ValueError as exc:
        raise ValueError("staged artifact path outside task workspace") from exc
    return path


@dataclass(frozen=True)
class StagedEvidenceOptions:
    phase: str = "staged"
    emit_path_findings: bool = True


@dataclass(frozen=True)
class StagedEvidenceRequest:
    ref: str
    task_workspace: Path
    evidence_contract: dict[str, object]
    options: StagedEvidenceOptions = StagedEvidenceOptions()


def staged_json_evidence_findings(request: StagedEvidenceRequest) -> list[dict[str, object]]:
    ref = request.ref
    task_workspace = request.task_workspace
    evidence_contract = request.evidence_contract
    if not evidence_contract:
        return []
    options = request.options
    try:
        path = artifact_path(ref, task_workspace)
    except ValueError:
        if not options.emit_path_findings:
            return []
        return [_path_outside_workspace_finding(ref, task_workspace, "Staged evidence path is outside task workspace.")]
    value = _staged_json_dict(path)
    if not isinstance(value, dict):
        return []
    source_records = source_refs(value.get("source_refs"))
    claim_records = claims(value.get("claims"))
    findings = _evidence_finding_dicts(
        _evaluate_staged_evidence(evidence_contract, source_records, claim_records, phase=options.phase),
        ref,
        path,
    )
    findings.extend(
        _metric_finding_dicts(
            delivery_quality_metric_findings(evidence_contract.get("metric_contracts"), source_records, claim_records),
            ref,
            path,
        )
    )
    return findings


def _staged_json_dict(path: Path) -> dict[str, object] | None:
    if not path.exists() or path.suffix.lower() != ".json":
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _evaluate_staged_evidence(
    evidence_contract: dict[str, object],
    source_records: list[dict[str, object]],
    claim_records: list[dict[str, object]],
    *,
    phase: str = "staged",
) -> object:
    return evaluate_evidence_contract(
        EvidenceContractRequest(
            source_refs=source_records,
            claims=claim_records,
            required_fields=sequence_strings(evidence_contract.get("required_fields")),
            allowed_value_types=sequence_strings(evidence_contract.get("allowed_value_types")) or ["exact"],
            min_confidence=_float_value(evidence_contract.get("min_confidence")),
            require_methodology_for_estimates=bool(evidence_contract.get("require_methodology_for_estimates", False)),
            require_verified=_requires_verified(evidence_contract, phase),
        )
    )


def _evidence_finding_dicts(report: object, ref: str, path: Path) -> list[dict[str, object]]:
    return [
        with_contract_trace(
            {
                "code": str(item.get("code") or "EVIDENCE_CONTRACT_FAILED"),
                "severity": str(item.get("severity") or "hard"),
                "stage_ref": ref,
                "location": str(path),
                "message": str(item.get("message") or "Evidence contract failed."),
                **{key: val for key, val in item.items() if key not in {"code", "severity", "message"}},
            },
            (
                trace_entry("staged_json_evidence", ref=ref, path=path),
                trace_entry("evidence_contract", code=str(item.get("code") or "")),
            ),
        )
        for item in report.findings
    ]


def _metric_finding_dicts(findings: object, ref: str, path: Path) -> list[dict[str, object]]:
    return [
        with_contract_trace(
            {
                "code": item.code,
                "severity": item.severity,
                "stage_ref": ref,
                "location": str(path),
                "message": item.message or "Metric quality contract failed.",
                **({"evidence": item.evidence} if item.evidence else {}),
            },
            (
                trace_entry("staged_metric_quality", ref=ref, path=path),
                trace_entry("metric_contract", code=str(item.code)),
            ),
        )
        for item in findings
    ]


def _float_value(value: object) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _requires_verified(evidence_contract: dict[str, object], phase: str) -> bool:
    if phase == "staged":
        return bool(
            evidence_contract.get(
                "staging_require_verified",
                evidence_contract.get("require_verified_during_staging", False),
            )
        )
    return bool(evidence_contract.get("require_verified", True))


def _display_path(ref: str, task_workspace: Path) -> Path:
    preferred = Path(str(ref or ""))
    return preferred.resolve(strict=False) if preferred.is_absolute() else (task_workspace / preferred).resolve(strict=False)


def _path_outside_workspace_finding(ref: str, task_workspace: Path, message: str) -> dict[str, object]:
    return _finding(
        "STAGED_ARTIFACT_PATH_OUTSIDE_WORKSPACE",
        ref,
        _display_path(ref, task_workspace),
        {"message": message},
    )


def _finding(code: str, ref: str, path: Path, detail: dict[str, object] | None = None) -> dict[str, object]:
    payload = detail or {}
    return with_contract_trace(
        {
            "code": code,
            "severity": "hard",
            "stage_ref": ref,
            "location": str(path),
            "message": str(payload.get("message") or "Staged checkpoint failed."),
            **{key: value for key, value in payload.items() if key != "message"},
        },
        (trace_entry("staged_checkpoint_acceptance", ref=ref, path=path, code=code),),
    )


__all__ = [
    "StagedEvidenceOptions",
    "StagedEvidenceRequest",
    "artifact_path",
    "staged_json_evidence_findings",
]
