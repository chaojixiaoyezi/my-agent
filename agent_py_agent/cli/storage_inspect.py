"""运维人员显式调用的离线目录快照；不构造 Agent，不碰正文或运行时配置。"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

from ..agent.common.home_paths import resolve_my_agent_home
from ..agent.common.nofollow_fs import open_directory_beneath
from ..agent.io.sqlite_pool import open_budgeted_sqlite
from ..agent.io.sqlite_probe import require_plain_sqlite_files
from ..agent.local_storage.cold_segment_engine import file_stamp
from ..agent.local_storage.stream_frames import STREAM_POLICIES, part_name
from ..agent.path_access_policy import SQLITE_SIDECAR_SUFFIXES
from ..agent.user_space.owner_resolver import (
    owner_identity_from_owner_id,
    resolve_owner_home_location,
)
from ..agent.user_space.runtime_paths import runtime_paths_for_agent


def _directories(home, parts):
    try:
        fd = open_directory_beneath(home, parts, require_dir_fd=True)
    except FileNotFoundError:
        return []
    try:
        with os.scandir(fd) as entries:
            return sorted(e.name for e in entries if e.is_dir(follow_symlinks=False))
    finally:
        os.close(fd)


def _owners(home):
    for name in _directories(home, ("owners", "local")):
        yield f"local/{name}"
    for provider in _directories(home, ("owners", "providers")):
        for group in ("users", "groups"):
            for name in _directories(home, ("owners", "providers", provider, group)):
                yield f"providers/{provider}/{group}/{name}"


def _snapshot_stamp(home, path):
    require_plain_sqlite_files(path, beneath=home)
    stamp = file_stamp(path.lstat())
    for suffix in SQLITE_SIDECAR_SUFFIXES:
        try:
            os.lstat(str(path) + suffix)
        except FileNotFoundError:
            continue
        raise ValueError("snapshot_unavailable")
    return stamp


def _catalog(home, path):
    # 只接受前后版本完全相同、两端均无旁件的静置库。不能拿活 WAL 的主文件当快照。
    before = _snapshot_stamp(home, path)
    uri = path.as_uri() + "?mode=ro&immutable=1"
    with closing(open_budgeted_sqlite(path, uri, uri=True, timeout=0)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.row_factory = sqlite3.Row
        rows = db.execute("""
            SELECT stream,bucket,part,first_day,format,epoch,count,committed_end,min_time,max_time,
                   state,retire_after FROM segment_catalog WHERE state!='retired'
            ORDER BY stream,bucket,part
        """).fetchall()
    if before != _snapshot_stamp(home, path):
        raise ValueError("snapshot_unavailable")
    return rows


def _reason(row, now):
    if row["state"] == "writing":
        return "unpublished_reservation"
    if row["state"] == "retiring":
        return "retirement_pending"
    if row["retire_after"] is None:
        return "no_expiry"
    return "within_retention" if row["retire_after"] > now else "expired_check_pins"


def inspect_storage(home: Path, *, owner: str | None = None, day: date | None = None) -> dict:
    """读取指定 home 的既有 owner；日期按 UTC 已发表原时刻的覆盖区间匹配。"""
    from ..agent.user_space.storage_control import count_inspected_route

    home = Path(home).absolute()
    parts, unavailable, now = [], [], time.time()
    routes = {"scope": "inspection", "decisions": 0, "exact": 0, "reasons": {}}
    seen = False
    try:
        for identity in ([owner] if owner else _owners(home)):
            seen = True
            location = resolve_owner_home_location(home, owner_identity_from_owner_id(identity))
            root = location.owner_home_dir
            count_inspected_route(routes, root)
            paths = [root / "owner_state.sqlite3"]
            if identity == "local/main":
                # 不加载插件或用户配置；仅探测宿主标准服务目录，不猜测外置网关的位置。
                gateway = runtime_paths_for_agent(None, home, location)["gateway_workspace"]
                paths.extend(gateway / f"gateway_{name}.sqlite3"
                             for name in ("queue", "delivery", "recovery"))
            found = False
            for path in paths:
                try:
                    require_plain_sqlite_files(path, beneath=home)
                except FileNotFoundError:
                    continue
                found = True
                try:
                    rows = _catalog(home, path)
                except (ValueError, OSError, sqlite3.Error):
                    unavailable.append(identity)
                    continue
                for row in rows:
                    if day is not None:
                        if not row["count"] or not (
                            datetime.fromtimestamp(row["min_time"], UTC).date() <= day
                            <= datetime.fromtimestamp(row["max_time"], UTC).date()
                        ):
                            continue
                    parts.append(dict(row) | {
                        "owner": identity, "period": STREAM_POLICIES[row["stream"]].period,
                        "name": part_name(row), "retention_reason": _reason(row, now),
                    })
            if not found:
                unavailable.append(identity)
    except (ValueError, OSError, KeyError, TypeError, OverflowError):
        return {"status": "snapshot_unavailable", "parts": []}
    return {"status": "snapshot_unavailable" if unavailable or not seen else "ok",
            "unavailable": sorted(set(unavailable)), "parts": parts, "routes": routes}


def cmd_storage_inspect(args) -> int:
    from ..agent.user_space.storage_control import status, status_line

    home = resolve_my_agent_home(args.home)
    result = inspect_storage(home, owner=args.owner, day=args.date)
    result["activation"] = status(home, owner=args.owner or "local/main")
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(status_line(result["activation"]))
        if routes := result.get("routes"):
            print(f"本次离线检查 路由判定={routes['decisions']} 至少一域精查={routes['exact']}（非网关缓存）")
            for code, item in sorted(routes["reasons"].items()):
                print(f"{code}={item['count']}：{item['message']}")
        if result["status"] != "ok":
            print("snapshot_unavailable：目录库缺失、正在写入或无法安全读取，请稍后检查静置快照。")
        print("用户 流 周期 分片 已提交条数 已提交字节 最早UTC秒 最晚UTC秒 状态 保留原因")
        for row in result["parts"]:
            print(*(row[k] for k in ("owner", "stream", "period", "name", "count", "committed_end",
                                      "min_time", "max_time", "state", "retention_reason")))
    return 0 if result["status"] == "ok" else 1
