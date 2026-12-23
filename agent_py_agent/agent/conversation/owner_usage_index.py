"""已退役的所有者用量小库历史路径常量（数据与 legacy_retirements 已迁入 runtime.db）。"""
from __future__ import annotations

from pathlib import Path

OWNER_USAGE_DB_NAME = ".owner-usage-index.sqlite3"
_LEGACY_SUFFIX = "-usage.sqlite3"


def owner_usage_db_path(source_or_dir: Path) -> Path:
    path = Path(source_or_dir)
    directory = path.parent if path.suffix == ".jsonl" else path
    return directory / OWNER_USAGE_DB_NAME


def legacy_thread_usage_db_path(source: Path) -> Path:
    return source.parent / f".{source.stem}{_LEGACY_SUFFIX}"
