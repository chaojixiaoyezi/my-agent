
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..settings.capability_config import CapabilityConfig
from ..settings.capability_config_models import (
    CapabilityConfigReloadResult as CapabilityConfigReloadResult,
)
from ..settings.capability_config_models import (
    CapabilityConfigSnapshot as CapabilityConfigSnapshot,
)


@dataclass(frozen=True)
class CapabilityConfigPatch:
    field: str
    value: Any
    reason: str = ""


@dataclass(frozen=True)
class CapabilityConfigPatchRequest:
    config_path: str | Path
    patches: list[CapabilityConfigPatch] = field(default_factory=list)
    apply: bool = False
    expected_version: str = ""
    actor: str = "agent"
    reason: str = ""
    audit_path: str | Path | None = None
    notice_path: str | Path | None = None
    scope: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class CapabilityConfigPatchResult:
    ok: bool
    applied: bool
    version_before: str
    version_after: str
    config: CapabilityConfig
    changed_fields: list[str] = field(default_factory=list)
    suggestions: list[dict[str, object]] = field(default_factory=list)
    blocked_fields: list[str] = field(default_factory=list)
    audit_path: str = ""
    notice_path: str = ""
    message: str = ""

    def to_dict(self) -> dict[str, object]:
        payload = asdict(self)
        payload["config"] = asdict(self.config)
        return payload
