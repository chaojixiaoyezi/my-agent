"""在 owner 路径边界内分页，并沿用 owner 维护的枚举流压力策略。"""
from __future__ import annotations

import os as os
from pathlib import Path

from ..common import bounded_walk
from ..common import nofollow_fs as nofollow_fs
from ..common.bounded_walk import _SCAN_LOCK as _SCAN_LOCK
from ..common.bounded_walk import _SCAN_STREAMS as _SCAN_STREAMS
from ..common.bounded_walk import _native_directory_supported as _native_directory_supported
from ..common.nofollow_fs import open_directory_beneath


def directory_page(root: Path, parts: tuple, cursor: dict, limit: int, *,
                   require_dir_fd: bool = True, visit=None, deadline=None, should_yield=None, checkpoint_bytes=4096) -> tuple[list[str], dict, bool]:
    from .owner_quota import _quota_scandir

    return bounded_walk.directory_page(
        root, parts, cursor, limit, require_dir_fd=require_dir_fd,
        native_directory_supported=_native_directory_supported, scandir=_quota_scandir,
        open_directory=open_directory_beneath, portable_page=_portable_page, visit=visit, deadline=deadline, should_yield=should_yield,
        checkpoint_bytes=checkpoint_bytes,
    )


def _portable_page(key, opened, state, identity, limit):
    from .owner_maintenance import _OWNER_MAINTENANCE_PRESSURE_REDUE_SECONDS

    return bounded_walk._portable_page(key, opened, state, identity, limit,
                                       pressure_redue_seconds=_OWNER_MAINTENANCE_PRESSURE_REDUE_SECONDS)
