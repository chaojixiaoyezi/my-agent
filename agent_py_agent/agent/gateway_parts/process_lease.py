"""请求租约复用本代实际 Gateway / worker 心跳，不创建第二个周期写者。"""
from __future__ import annotations

import math
import time

from .io import read_json_snapshot

COMPAT_LEASE_SECONDS = 60.0
# 给仍按旧请求列判断的进程留出调度和文件竞争余量。
MIN_COMPAT_STALE_SECONDS = 90.0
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


def _heartbeat_location(paths, lease):
    if not isinstance(lease, dict):
        return None
    worker = lease.get("worker")
    generation = lease.get("generation")
    if worker == "C" and isinstance(generation, str):
        return paths.heartbeat
    if type(worker) is int and worker >= 0 and isinstance(generation, str) and generation:
        return paths.root / "workers" / f"w{worker}.json"
    return None


def _matching_heartbeat(paths, lease, identity, now: float) -> dict:
    path = _heartbeat_location(paths, lease)
    if path is None:
        return {}
    row = read_json_snapshot(path, trusted_root=paths.root, context="gateway.lease.process").payload
    if not _same_identity(row.get("process_identity"), identity):
        return {}
    if row.get("c_run_id", "") != lease["generation"]:
        return {}
    if lease["worker"] == "C":
        if row.get("status") != "running" or row.get("request_lease_mode") not in ("bridge", "process"):
            return {}
    elif row.get("worker") != lease["worker"]:
        return {}
    updated = row.get("updated_at")
    try:
        fresh = type(updated) in (float, int) and math.isfinite(updated) and 0 <= now - updated < _PROCESS_HEARTBEAT_MAX_AGE
    except OverflowError:
        fresh = False
    return row if fresh else {}


def claim_process_lease(paths, identity, partition, route) -> dict | None:
    if partition is not None:
        lease = {"worker": partition.index, "generation": partition.c_run_id, "mode": "bridge"}
    else:
        generation = route.get("c_run_id", "") if isinstance(route, dict) else ""
        lease = {"worker": "C", "generation": generation, "mode": "bridge"}
    row = _matching_heartbeat(paths, lease, identity, time.time())
    if not row:
        return None
    if lease["worker"] == "C":
        lease["mode"] = row["request_lease_mode"]
    return lease


def process_lease_stale(paths, lease, identity, *, now: float, startup: bool, observations=None) -> bool:
    from .daemon_metadata import process_identity_is_live

    if not _same_identity(identity, identity):
        return False
    path = _heartbeat_location(paths, lease)
    if path is None:
        return process_identity_is_live(identity) is False
    key = (path, lease["generation"], *(identity[k] for k in _IDENTITY_KEYS))
    if observations is not None and key in observations:
        return observations[key]
    # 心跳失读、陈旧或观察不到出生均不能证明活进程已丢失执行权。
    stale = ((startup or not _matching_heartbeat(paths, lease, identity, now))
             and process_identity_is_live(identity) is False)
    if observations is not None:
        observations[key] = stale
    return stale
