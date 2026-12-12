from __future__ import annotations

from dataclasses import dataclass

from ..common.json_io import read_json_object_report
from .home_layout import MyAgentHomePaths


@dataclass(frozen=True)
class HomeBackupSnapshotsReport:
    snapshots: list[dict[str, object]]
    load_errors: list[dict[str, object]]


def latest_home_backup_snapshots_report(home: MyAgentHomePaths, *, limit: int = 10) -> HomeBackupSnapshotsReport:
    if not home.system_backups_dir.exists():
        return HomeBackupSnapshotsReport([], [])
    rows: list[dict[str, object]] = []
    load_errors: list[dict[str, object]] = []
    for manifest_path in sorted(home.system_backups_dir.glob("backup_*/manifest.json"), reverse=True):
        report = read_json_object_report(manifest_path, context="home_backup.manifest")
        if report.load_error:
            load_errors.append(report.load_error)
        payload = report.payload
        if payload.get("mode") != "snapshot":
            continue
        rows.append(
            {
                "backup_dir": str(manifest_path.parent),
                "manifest_path": str(manifest_path),
                "created_at": str(payload.get("created_at") or ""),
                "updated_at": str(payload.get("updated_at") or ""),
                "reason": str(payload.get("reason") or ""),
                "copied_roots": list(payload.get("copied_roots") or []),
            }
        )
        if limit > 0 and len(rows) >= limit:
            break
    return HomeBackupSnapshotsReport(rows, load_errors)


__all__ = [
    "HomeBackupSnapshotsReport",
    "latest_home_backup_snapshots_report",
]
