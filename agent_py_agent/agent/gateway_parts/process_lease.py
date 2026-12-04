"""请求租约复用当前 Gateway 进程的心跳与出生身份。"""
from __future__ import annotations

import math
import time

from .io import read_json_snapshot
from .standalone_sources import is_standalone_process_lease

# 旧格式未显式写明期限时使用的处理租约有效时间。
COMPAT_LEASE_SECONDS = 60.0
# 给仍按旧请求列判断的进程留出调度和文件竞争余量。
MIN_COMPAT_STALE_SECONDS = 90.0
# 处理进程心跳仍可作为存活依据的最大时间差。
_PROCESS_HEARTBEAT_MAX_AGE = 15.0
_IDENTITY_KEYS = ("host_id", "pid", "start_time")


def _same_identity(actual: object, expected: object) -> bool:
    return (
        isinstance(actual, dict)
        and isinstance(expected, dict)
        and type(expected.get("pid")) is int
        and expected["pid"] > 0
        and isinstance(expected.get("host_id"), str)
        and bool(expected["host_id"])
        and type(expected.get("start_time")) in (str, int)
        and bool(expected["start_time"])
        and all(type(actual.get(key)) is type(expected[key]) and actual[key] == expected[key]
                for key in _IDENTITY_KEYS)
    )


def _matching_heartbeat(paths, identity, now: float) -> dict:
    row = read_json_snapshot(paths.heartbeat, trusted_root=paths.root, context="gateway.lease.process").payload
    if (not _same_identity(row.get("process_identity"), identity) or row.get("c_run_id", "") != ""
            or row.get("status") != "running" or row.get("request_lease_mode") not in ("bridge", "process")):
        return {}
    updated = row.get("updated_at")
    try:
        fresh = type(updated) in (float, int) and math.isfinite(updated) and 0 <= now - updated < _PROCESS_HEARTBEAT_MAX_AGE
    except OverflowError:
        fresh = False
    return row if fresh else {}


def claim_process_lease(paths, identity) -> dict | None:
    row = _matching_heartbeat(paths, identity, time.time())
    if not row:
        return None
    return {"worker": "C", "generation": "", "mode": row["request_lease_mode"]}


def process_lease_liveness(paths, lease, identity, *, now: float, startup: bool, observations=None) -> bool | None:
    """判断进程租约存活、失效或证据不足。"""
    from .daemon_metadata import process_identity_is_live

    if not is_standalone_process_lease(lease) or not _same_identity(identity, identity):
        return None
    key = (paths.heartbeat, *(identity[k] for k in _IDENTITY_KEYS))
    if observations is not None and key in observations:
        return observations[key]
    # 心跳失读、陈旧或观察不到出生均不能证明活进程已丢失执行权。
    live = True if not startup and _matching_heartbeat(paths, identity, now) else process_identity_is_live(identity)
    if observations is not None:
        observations[key] = live
    return live
