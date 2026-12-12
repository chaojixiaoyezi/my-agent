from __future__ import annotations

from pathlib import Path

from agent_py_agent.agent.contracts.artifact_acceptance import validate_artifact
from agent_py_agent.agent.contracts.artifact_acceptance_models import ArtifactAcceptanceRequest
from agent_py_agent.agent.contracts.staged_checkpoint import (
    StagedEvidenceRequest,
    staged_json_evidence_findings,
)
from agent_py_agent.tests.support.xlsx_fixtures import write_xlsx_fixture


def test_xlsx_acceptance_checks_required_columns_and_sheet_count(tmp_path: Path) -> None:
    write_xlsx_fixture(tmp_path, 
        {
            "path": "report.xlsx",
            "sheets": [
                {"name": "summary", "rows": [{"记录名": "demo", "地址": "https://example.com"}]},
                {"name": "detail", "rows": [{"记录名": "demo", "指标值": 42}]},
            ],
        }
    )
    report = validate_artifact(
        ArtifactAcceptanceRequest(
            path=tmp_path / "report.xlsx",
            workspace_root=tmp_path,
            validation_contract={
                "required_sheets_min": 2,
                "required_columns": ["记录名", "地址", "指标值"],
            },
        )
    )

    assert report.ok, report.to_dict()


def test_xlsx_acceptance_warns_missing_required_columns(tmp_path: Path) -> None:
    write_xlsx_fixture(tmp_path, 
        {
            "path": "report.xlsx",
            "sheets": [{"name": "summary", "rows": [{"记录名": "demo"}]}],
        }
    )
    report = validate_artifact(
        ArtifactAcceptanceRequest(
            path=tmp_path / "report.xlsx",
            workspace_root=tmp_path,
            validation_contract={
                "required_sheets_min": 2,
                "required_columns": ["记录名", "地址"],
            },
        )
    )
    codes = {finding.code for finding in report.findings}

    assert report.ok
    assert "XLSX_TOO_FEW_SHEETS" in codes
    assert "XLSX_MISSING_REQUIRED_COLUMNS" in codes
    assert {finding.severity for finding in report.findings} == {"warning"}


def test_xlsx_acceptance_warns_blank_required_column_values(tmp_path: Path) -> None:
    write_xlsx_fixture(tmp_path, 
        {
            "path": "report.xlsx",
            "sheets": [
                {
                    "name": "weekly",
                    "columns": ["记录名", "地址", "指标值"],
                    "rows": [{"记录名": "", "地址": "https://example.com/demo", "指标值": "42"}],
                }
            ],
        }
    )
    report = validate_artifact(
        ArtifactAcceptanceRequest(
            path=tmp_path / "report.xlsx",
            workspace_root=tmp_path,
            validation_contract={
                "required_columns": ["记录名", "地址", "指标值"],
            },
        )
    )
    codes = {finding.code for finding in report.findings}

    assert report.ok
    assert "XLSX_REQUIRED_COLUMN_EMPTY_VALUES" in codes
    assert {finding.severity for finding in report.findings} == {"warning"}


def test_xlsx_acceptance_warns_unsourced_staged_source_json(tmp_path: Path) -> None:
    source = tmp_path / "source_data.json"
    source.write_text(
        """
{
  "sheets": [
    {
      "name": "weekly",
      "columns": ["记录名", "地址", "指标值"],
      "rows": [{"记录名": "demo", "地址": "https://example.com/demo", "指标值": 42}]
    }
  ]
}
""".strip(),
        encoding="utf-8",
    )
    write_xlsx_fixture(tmp_path, {"path": "report.xlsx", "source_json_path": "source_data.json"})
    report = validate_artifact(
        ArtifactAcceptanceRequest(
            path=tmp_path / "report.xlsx",
            workspace_root=tmp_path,
            validation_contract={
                "required_columns": ["记录名", "地址", "指标值"],
                "staging_contract": {
                    "source_json_ref": "source_data.json",
                },
                "evidence_contract": {
                    "required_fields": ["指标值"],
                    "require_verified": True,
                },
            },
        )
    )

    codes = {finding.code for finding in report.findings}
    assert report.ok
    assert "EVIDENCE_REQUIRED_FIELD_MISSING" in codes
    assert {finding.severity for finding in report.findings} == {"warning"}


def _evidence(root: Path, contract: dict[str, object]) -> list[dict[str, object]]:
    return staged_json_evidence_findings(StagedEvidenceRequest("outputs/table_report/source_data.json", root, contract))


def test_staged_evidence_rejects_absolute_path_outside_workspace(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside-source.json"
    findings = staged_json_evidence_findings(
        StagedEvidenceRequest(str(outside), tmp_path, {"required_fields": ["name"]})
    )
    assert [finding["code"] for finding in findings] == ["STAGED_ARTIFACT_PATH_OUTSIDE_WORKSPACE"]


def test_staged_evidence_allows_pending_claims_until_final_gate(tmp_path: Path) -> None:
    _write_pending_source(tmp_path)
    contract = {"required_fields": ["指标值"], "require_verified": True}
    findings = _evidence(tmp_path, contract)
    assert "EVIDENCE_CLAIM_UNVERIFIED" not in {finding["code"] for finding in findings}

    strict_findings = _evidence(tmp_path, {**contract, "staging_require_verified": True})
    assert "EVIDENCE_CLAIM_UNVERIFIED" in {finding["code"] for finding in strict_findings}


def _write_pending_source(root: Path) -> None:
    source = root / "outputs/table_report/source_data.json"
    source.parent.mkdir(parents=True)
    source.write_text(
        """
{
  "source_refs": [{"source_id": "src-1", "uri": "https://example.com/ranking"}],
  "claims": [
    {
      "claim_id": "growth-1",
      "field": "指标值",
      "value": "120",
      "source_ids": ["src-1"],
      "verification_status": "PENDING",
      "value_type": "exact"
    }
  ],
  "rows": [{"记录名": "demo", "地址": "https://example.com", "指标值": "120"}]
}
""".strip(),
        encoding="utf-8",
    )


def test_staged_evidence_rejects_metric_kind_mismatch(tmp_path: Path) -> None:
    _write_metric_mismatch_source(tmp_path)
    findings = _evidence(tmp_path, {
        "required_fields": ["指标值"],
        "require_verified": True,
        "metric_contracts": [{"field": "指标值", "expected_kind": "time_window_delta", "required_window": True}],
    })
    assert "METRIC_KIND_MISMATCH" in {finding["code"] for finding in findings}


def test_staged_evidence_accepts_declared_estimates(tmp_path: Path) -> None:
    _write_estimated_source(tmp_path)
    assert _evidence(tmp_path, {
        "allowed_value_types": ["exact", "estimated"],
        "min_confidence": 0.5,
        "require_methodology_for_estimates": True,
        "require_verified": True,
        "required_fields": ["指标值"],
    }) == []


def _write_estimated_source(root: Path) -> None:
    source = root / "outputs/table_report/source_data.json"
    source.parent.mkdir(parents=True)
    source.write_text(
        """
{
  "sheets": [
    {
      "name": "汇总",
      "columns": ["记录名", "地址", "指标值"],
      "rows": [{"记录名": "demo", "地址": "https://example.com", "指标值": "~100-120"}]
    }
  ],
  "source_refs": [{"source_id": "src-1", "uri": "https://example.com/ranking"}],
  "claims": [
    {
      "claim_id": "growth-1",
      "field": "指标值",
      "value": "~100-120",
      "source_ids": ["src-1"],
      "confidence": 0.7,
      "verification_status": "VERIFIED",
      "value_type": "estimated",
      "methodology": "weekly ranking overlap and current repository snapshot"
    }
  ]
}
""".strip(),
        encoding="utf-8",
    )


def _write_metric_mismatch_source(root: Path) -> None:
    source = root / "outputs/table_report/source_data.json"
    source.parent.mkdir(parents=True)
    source.write_text(
        """
{
  "sheets": [
    {
      "name": "汇总",
      "rows": [{"记录名": "demo", "地址": "https://example.com", "指标值": 4991}]
    }
  ],
  "source_refs": [
    {
      "source_id": "src-current",
      "uri": "https://api.example.invalid/repos/demo",
      "metric_kind": "point_in_time_total"
    }
  ],
  "claims": [
    {
      "claim_id": "claim-growth",
      "field": "指标值",
      "value": 4991,
      "source_ids": ["src-current"],
      "verification_status": "VERIFIED",
      "value_type": "exact",
      "metric_kind": "point_in_time_total"
    }
  ]
}
""".strip(),
        encoding="utf-8",
    )
