
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..common.json_io import read_settled_json_report
from ..common.opaque_id import OpaqueIdError, validate_opaque_id
from ..common.settled_files import settled_names
from .home_layout import MyAgentHomePaths

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OwnerTemporaryGrant:
    grant_id: str
    path: Path
    status: str
    granted_to: str
    capability: str
    path_prefix: str
    expires_at: str
    reason: str = ""


@dataclass(frozen=True)
class TemporaryGrantsReport:
    grants: list[OwnerTemporaryGrant]
    load_errors: list[dict[str, object]]


def list_temporary_grants(home: MyAgentHomePaths, *, status: str = "") -> list[OwnerTemporaryGrant]:
    return list_temporary_grants_report(home, status=status).grants


def list_temporary_grants_report(home: MyAgentHomePaths, *, status: str = "") -> TemporaryGrantsReport:
    return grants_report_for_dir(home.owner_temporary_grants_dir, status=status)


def grants_report_for_dir(directory: Path, *, status: str = "") -> TemporaryGrantsReport:
    """从指定目录读取同一 JSON 格式的临时授权记录。

    该函数只负责解析历史与 owner 临时授权数据，不赋予 Full Access；管理员 Full Access
    只能由本地 main 入口的结构化 access_mode 决定。目录不存在时 glob 返回空、不报错。
    """
    wanted = str(status or "").strip()
    grants: list[OwnerTemporaryGrant] = []
    load_errors: list[dict[str, object]] = []
    for name in settled_names(directory):
        if not name.endswith(".json"):
            continue
        path = directory / name
        try:
            validate_opaque_id(path.stem, kind="grant_id")
        except OpaqueIdError:
            logger.debug("Skipping non-canonical grant path=%s", path)
            continue
        report = _read_payload_report(path)
        if report.load_error is not None:
            load_errors.append(report.load_error)
            continue
        if report.payload == {}:
            continue
        row = _grant_from_payload(path, report.payload)
        if not wanted or row.status == wanted:
            grants.append(row)
    return TemporaryGrantsReport(grants, load_errors)


def _grant_from_payload(path: Path, payload: dict[str, Any]) -> OwnerTemporaryGrant:
    return OwnerTemporaryGrant(
        grant_id=str(payload.get("grant_id") or path.stem),
        path=path,
        status=str(payload.get("status") or "active"),
        granted_to=str(payload.get("granted_to") or ""),
        capability=str(payload.get("capability") or ""),
        path_prefix=str(payload.get("path_prefix") or ""),
        expires_at=str(payload.get("expires_at") or ""),
        reason=str(payload.get("reason") or ""),
    )


def _read_payload_report(path: Path):
    return read_settled_json_report(path, context="temporary_grants.read")


__all__ = [
    "OwnerTemporaryGrant",
    "TemporaryGrantsReport",
    "grants_report_for_dir",
    "list_temporary_grants",
    "list_temporary_grants_report",
]
