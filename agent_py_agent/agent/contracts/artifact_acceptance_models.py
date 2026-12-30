
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from ..action_protocol import ArtifactRef
from ..common.nofollow_fs import private_file_digest, resolve_owner_path
from .contract_validation_recovery import recovery_for_findings


@dataclass(frozen=True)
class ArtifactAcceptanceRequest:
    path: Path
    workspace_root: Path | None = None
    validation_contract: dict[str, object] | None = None
    reference_roots: tuple[Path | str, ...] = ()


@dataclass(frozen=True)
class ArtifactFinding:
    code: str
    severity: str
    message: str
    location: str = ""
    value: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "location": self.location,
            "value": self.value,
        }


def hard_artifact_finding(code: str, message: str, location: str = "", value: str = "") -> ArtifactFinding:
    return ArtifactFinding(code=code, severity="hard", message=message, location=location, value=value)


def artifact_evidence_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def advisory_artifact_finding(finding: ArtifactFinding) -> ArtifactFinding:
    """Return a non-blocking copy of a quality or coverage finding."""

    return ArtifactFinding(
        code=finding.code,
        severity="warning",
        message=finding.message,
        location=finding.location,
        value=finding.value,
    )


def advisory_artifact_findings(findings: list[ArtifactFinding]) -> list[ArtifactFinding]:
    """Downgrade subjective/content contract findings to closeout warnings."""

    return [advisory_artifact_finding(item) for item in findings]


@dataclass(frozen=True)
class ArtifactAcceptanceReport:
    ok: bool
    artifact_ref: str
    artifact_kind: str = "generic"
    findings: list[ArtifactFinding] = field(default_factory=list)
    recovery: dict[str, object] | None = None

    def to_dict(self) -> dict[str, object]:
        denied = any(item.code in {"ARTIFACT_PATH_OUTSIDE_WORKSPACE", "ARTIFACT_PATH_UNSAFE"} for item in self.findings)
        payload = {
            "ok": self.ok,
            "artifact_ref": self.artifact_ref,
            "artifact_ref_payload": artifact_ref_payload(self.artifact_ref, self.artifact_kind, read_file=not denied).to_dict(),
            "artifact_kind": self.artifact_kind,
            "findings": [item.to_dict() for item in self.findings],
        }
        recovery = self.recovery or recovery_for_findings("artifact_acceptance", payload["findings"])
        if recovery is not None:
            payload["recovery"] = recovery
        return payload


def artifact_ref_payload(path: str | Path, kind: str = "", *, read_file: bool = True) -> ArtifactRef:
    artifact_path = Path(path)
    resolved, digest, size = artifact_path.absolute(), "", 0
    if read_file:
        try:
            resolved = resolve_owner_path(artifact_path)
            digest, size = private_file_digest(resolved)
        except OSError:  # absent: 缺失或不可信的文件没有已核实的摘要和长度。
            resolved = artifact_path.absolute()
    suffix_kind = kind or kind_for_path(artifact_path)
    return ArtifactRef(
        artifact_id=_artifact_id(resolved, digest),
        path=str(artifact_path),
        kind=suffix_kind,
        hash=digest,
        size_bytes=size,
    )


def kind_for_path(path: Path) -> str:
    return path.suffix.lower().lstrip(".") or "generic"


def _artifact_id(path: Path, digest: str) -> str:
    seed = f"{path}:{digest}"
    return f"artifact:{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:16]}"


__all__ = [
    "ArtifactAcceptanceReport",
    "ArtifactAcceptanceRequest",
    "ArtifactFinding",
    "advisory_artifact_finding",
    "advisory_artifact_findings",
    "artifact_ref_payload",
    "kind_for_path",
]
