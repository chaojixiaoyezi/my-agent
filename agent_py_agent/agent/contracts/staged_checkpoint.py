from __future__ import annotations

from dataclasses import dataclass

from ..common.value_parsing import sequence_strings


def contains_nonempty_list(value: object) -> bool:
    if isinstance(value, list):
        return bool(value) and any(list_item_has_data(item) for item in value)
    if isinstance(value, dict):
        return any(contains_nonempty_list(item) for item in value.values())
    return False


def tabular_json_shape_issue(
    value: object,
    *,
    required_columns: list[str] | None = None,
    required_sheets_min: int = 0,
) -> dict[str, str]:
    required = required_columns or []
    if not _needs_table_validation(value, required, required_sheets_min):
        return {}
    sheets = _tabular_sheet_candidates(value, required_columns=required)
    if not sheets:
        return {"code": "STAGED_JSON_NO_ROWS"}
    if count_issue := _sheet_count_issue(sheets, required_sheets_min):
        return count_issue
    return _first_sheet_shape_issue(sheets, required)


def _needs_table_validation(value: object, required_columns: list[str], required_sheets_min: int) -> bool:
    return bool(required_columns or required_sheets_min or (isinstance(value, dict) and "sheets" in value))


def _sheet_count_issue(sheets: list[dict[str, object]], required_sheets_min: int) -> dict[str, str]:
    if required_sheets_min <= 0 or len(sheets) >= required_sheets_min:
        return {}
    return {
        "code": "STAGED_JSON_TOO_FEW_SHEETS",
        "sheet_count": str(len(sheets)),
        "required_sheets_min": str(required_sheets_min),
    }


def _first_sheet_shape_issue(sheets: list[dict[str, object]], required_columns: list[str]) -> dict[str, str]:
    seen_names: set[str] = set()
    for index, sheet in enumerate(sheets):
        if name_issue := _sheet_name_issue(sheet, index, seen_names):
            return name_issue
        rows = sheet.get("rows")
        if not isinstance(rows, list) or not any(list_item_has_data(row) for row in rows):
            return {"code": "STAGED_JSON_NO_ROWS", "sheet_name": str(sheet.get("name") or "")}
        if columns_issue := _sheet_columns_issue(sheet, rows, index, required_columns=required_columns):
            return columns_issue
    return {}


def _sheet_name_issue(sheet: dict[str, object], index: int, seen_names: set[str]) -> dict[str, str]:
    name = str(sheet.get("name") or "").strip()
    if not name:
        return _shape_issue("sheet.name", index)
    if name in seen_names:
        return {"code": "STAGED_JSON_DUPLICATE_SHEET_NAMES", "sheet_name": name}
    seen_names.add(name)
    return {}


def _tabular_sheet_candidates(value: object, *, required_columns: list[str]) -> list[dict[str, object]]:
    if isinstance(value, list):
        return [{"name": "Sheet1", "rows": value}] if required_columns else []
    if not isinstance(value, dict):
        return []
    return _dict_sheet_candidates(value, required_columns)


def _dict_sheet_candidates(value: dict[str, object], required_columns: list[str]) -> list[dict[str, object]]:
    sheets = value.get("sheets")
    if isinstance(sheets, list):
        return [item for item in sheets if isinstance(item, dict)]
    if not required_columns:
        return []
    rows = value.get("rows")
    if isinstance(rows, list):
        return [{"name": str(value.get("name") or "Sheet1"), "columns": value.get("columns"), "rows": rows}]
    return [{"name": str(key), "rows": item} for key, item in value.items() if isinstance(item, list) and item]


def _sheet_columns_issue(
    sheet: dict[str, object],
    rows: list[object],
    index: int,
    *,
    required_columns: list[str],
) -> dict[str, str]:
    columns = sheet.get("columns")
    if columns is None and not required_columns:
        return {}
    normalized = _normalized_columns(columns, rows, index)
    if isinstance(normalized, dict):
        return normalized
    if required_issue := _required_columns_issue(normalized, required_columns, index):
        return required_issue
    return _first_row_columns_issue(rows, normalized, required_columns, index)


def _normalized_columns(columns: object, rows: list[object], index: int) -> list[str] | dict[str, str]:
    if columns is not None and (not isinstance(columns, list) or not columns):
        return _shape_issue("sheet.columns", index)
    values = [str(column).strip() for column in columns] if isinstance(columns, list) else _row_columns(rows)
    return _shape_issue("sheet.columns", index) if any(not column for column in values) else values


def _required_columns_issue(columns: list[str], required_columns: list[str], index: int) -> dict[str, str]:
    missing_required = [column for column in required_columns if column not in columns]
    if not missing_required:
        return {}
    return {
        "code": "STAGED_JSON_REQUIRED_COLUMNS_MISSING",
        "sheet_index": str(index),
        "missing_columns": ",".join(missing_required),
    }


def _first_row_columns_issue(
    rows: list[object],
    columns: list[str],
    required_columns: list[str],
    sheet_index: int,
) -> dict[str, str]:
    for row_index, row in enumerate(rows):
        if not isinstance(row, dict):
            return _shape_issue("sheet.rows", sheet_index, row_index=row_index)
        if missing := [column for column in columns if column not in row]:
            return _row_issue("STAGED_JSON_TABLE_SHAPE_INVALID", sheet_index, row_index, {"missing_columns": missing})
        if empty := [column for column in required_columns if column in columns and not _cell_value_present(row.get(column))]:
            return _row_issue("STAGED_JSON_REQUIRED_COLUMN_EMPTY_VALUES", sheet_index, row_index, {"empty_columns": empty})
    return {}


def _row_issue(code: str, sheet_index: int, row_index: int, fields: dict[str, list[str]]) -> dict[str, str]:
    issue = {"code": code, "sheet_index": str(sheet_index), "row_index": str(row_index)}
    issue.update({key: ",".join(value) for key, value in fields.items()})
    return issue


def _cell_value_present(value: object) -> bool:
    if value is None:
        return False
    return bool(str(value).strip())


def _row_columns(rows: list[object]) -> list[str]:
    columns: list[str] = []
    for row in rows:
        if isinstance(row, dict):
            columns.extend(str(key) for key in row if str(key) not in columns)
    return columns


def _shape_issue(field: str, index: int, *, row_index: int | None = None) -> dict[str, str]:
    issue = {
        "code": "STAGED_JSON_TABLE_SHAPE_INVALID",
        "field": field,
        "sheet_index": str(index),
    }
    if row_index is not None:
        issue["row_index"] = str(row_index)
    return issue


def list_item_has_data(item: object) -> bool:
    if isinstance(item, list):
        return bool(item) and any(list_item_has_data(child) for child in item)
    if isinstance(item, dict):
        nested_values = [value for value in item.values() if isinstance(value, (list, dict))]
        if nested_values:
            return any(contains_nonempty_list(value) for value in nested_values)
        return any(_scalar_has_data(value) for value in item.values())
    return _scalar_has_data(item)


def _scalar_has_data(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True


__all__ = ["contains_nonempty_list", "tabular_json_shape_issue"]

# Staged checkpoint file loading
import json
from pathlib import Path


def artifact_path(ref: str, task_workspace: Path) -> Path:
    preferred = Path(str(ref or ""))
    path = preferred.resolve(strict=False) if preferred.is_absolute() else (task_workspace / preferred).resolve(strict=False)
    try:
        path.relative_to(task_workspace.resolve(strict=False))
    except ValueError as exc:
        raise ValueError("staged artifact path outside task workspace") from exc
    return path


from .contract_trace import trace_entry, with_contract_trace
from .delivery_quality_checks import delivery_quality_metric_findings
from .evidence_contract import (
    EvidenceContractRequest,
    claims,
    evaluate_evidence_contract,
    source_refs,
)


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
