
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..common.json_io import read_json_object_report
from ..common.opaque_id import OpaqueIdError, validate_opaque_id
from .home_layout import MyAgentHomePaths

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OwnerCapabilityRequest:
    request_id: str
    path: Path
    status: str
    capability: str
    requested_by: str
    task_id: str = ""
    reason: str = ""
    note: str = ""
    expires_at: str = ""


@dataclass(frozen=True)
class CapabilityRequestsReport:
    requests: list[OwnerCapabilityRequest]
    load_errors: list[dict[str, object]]


def list_capability_requests_report(home: MyAgentHomePaths, *, status: str = "") -> CapabilityRequestsReport:
    wanted = str(status or "").strip()
    rows: list[OwnerCapabilityRequest] = []
    load_errors: list[dict[str, object]] = []
    if not home.owner_capability_requests_dir.exists():
        return CapabilityRequestsReport(rows, load_errors)
    for path in sorted(home.owner_capability_requests_dir.glob("*.json")):
        try:
            validate_opaque_id(path.stem, kind="request_id")
        except OpaqueIdError:
            logger.debug("Skipping non-canonical capability request path=%s", path)
            continue
        payload, load_error = _read_payload_report(path)
        if load_error is not None:
            load_errors.append(load_error)
            continue
        if payload == {}:
            continue
        item = _request_from_payload(path, payload)
        if not wanted or item.status == wanted:
            rows.append(item)
    return CapabilityRequestsReport(rows, load_errors)


def _request_from_payload(path: Path, payload: dict[str, Any]) -> OwnerCapabilityRequest:
    return OwnerCapabilityRequest(
        request_id=str(payload.get("request_id") or path.stem),
        path=path,
        status=str(payload.get("status") or "open"),
        capability=str(payload.get("capability") or ""),
        requested_by=str(payload.get("requested_by") or ""),
        task_id=str(payload.get("task_id") or ""),
        reason=str(payload.get("reason") or ""),
        note=str(payload.get("note") or ""),
        expires_at=str(payload.get("expires_at") or ""),
    )


def _read_payload_report(path: Path) -> tuple[dict[str, Any], dict[str, object] | None]:
    report = read_json_object_report(path, context="owner_capability_request.read")
    return report.payload, report.load_error


__all__ = [
    "CapabilityRequestsReport",
    "OwnerCapabilityRequest",
    "list_capability_requests_report",
]
