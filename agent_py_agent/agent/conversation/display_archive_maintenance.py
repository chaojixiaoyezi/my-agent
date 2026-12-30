"""展示原文按 UTC 日整份过期。旧目录只清理，进度只归原维护通道。"""
from __future__ import annotations

import os
import re
import stat
from contextlib import contextmanager, nullcontext
from datetime import date
from heapq import nsmallest
from itertools import islice
from pathlib import Path

from ..common.bounded_walk import directory_page
from ..common.nofollow_fs import open_directory_beneath
from ..common.sharded_dir_routing import is_hex_bucket_name
from .display_archive import _ARCHIVE_ID, _EPOCH

_LEAF = re.compile(r"(?:manifest|pages_bundle|0|[1-9][0-9]*)\.json|\.(?:manifest|pages_bundle)\.json\.[0-9a-f]{32}\.tmp|"
                   r"\.(?:manifest|0|[1-9][0-9]*)\.json\.tmp-[0-9a-f]{32}")
_CURSOR_FILE = ".display_archives.cursor.json"


@contextmanager
def _directory(parent, name):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _check_leaf(parent, name):
    info = os.lstat(name, dir_fd=parent)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("展示归档不是单链接普通文件")


def _remove_old(parent, name, cutoff):
    info = os.lstat(name, dir_fd=parent)
    # 没到期的只看这一眼。旧版最后一次改动（合页或只留说明）超过 14 天，整档一起走。
    if info.st_mtime >= cutoff:
        return 0
    with _directory(parent, name) as folder, os.scandir(folder) as entries:
        leaves = [entry.name for entry in entries]
        # 先查完全部文件再动手，遇到未知项或链接要整档留下。
        if not os.path.samestat(info, os.fstat(folder)) or not all(map(_LEAF.fullmatch, leaves)):
            raise OSError("展示归档目录已变化或有未知文件")
        for leaf in leaves:
            _check_leaf(folder, leaf)
        for leaf in leaves:
            os.unlink(leaf, dir_fd=folder)
        os.rmdir(name, dir_fd=parent)
        return 1


def _expire_days(root, today, result):
    with _directory(root, "display_days") as days:
        for name in os.listdir(days):
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.pages", name):
                continue
            try:
                day = (date.fromisoformat(name[:10]) - _EPOCH).days
            except ValueError:  # keep: 日历中不存在的日期不属于归档，保留原文件。
                continue
            if day + 15 <= today:
                try:
                    _check_leaf(days, name)
                    os.unlink(name, dir_fd=days)
                    result["removed"] += 1
                except OSError:  # keep: 单日无法安全删除，计入 display_archive_errors，继续下一天。
                    result["errors"] += 1


def _sweep(root, cursor, now, maximum, result):
    bucket, after = cursor.get("bucket", ""), cursor.get("after", "")
    if not isinstance(bucket, str) or not isinstance(after, str):
        raise OSError("展示归档维护游标的桶和目录名必须为字符串")
    if not bucket and not after and "page" not in cursor:
        try:
            _check_leaf(root, _CURSOR_FILE)
            os.unlink(_CURSOR_FILE, dir_fd=root)
        except FileNotFoundError:  # absent: 仅旧版有此游标，已清除就不再创建。
            pass
        except OSError:  # keep: 不安全的旧游标留下，计入 display_archive_errors。
            result["errors"] += 1
        try:
            _expire_days(root, int(now // 86400), result)
        except FileNotFoundError:  # absent: 从未写过按日归档的会话根只有旧目录。
            pass
        except OSError:  # keep: 日目录不能安全打开，记错后继续旧目录。
            result["errors"] += 1
    # 沿用原始目录项预算。能看完整个目录就按旧名字续扫，超过一片才需要持久化目录续点。
    remaining = max(64, maximum * 16)
    folders = cursor.get("folders", [""])
    if not isinstance(folders, list) or not all(isinstance(f, str) and (not f or is_hex_bucket_name(f))
                                                for f in folders):
        raise OSError("展示归档维护游标中的目录名无效")
    pending = set(folders)
    page = cursor.get("page")
    if page is not None and (not isinstance(page, dict) or not isinstance(page.get("pending", ""), str)):
        raise OSError("展示归档维护游标中的续点无效")

    def eligible(name):
        if not shard and is_hex_bucket_name(name):
            if name >= bucket:
                pending.add(name)
            return False
        return (shard >= bucket and (shard != bucket or name > after)
                and name.startswith(shard) and _ARCHIVE_ID.fullmatch(name))

    def ordered(entries):
        nonlocal remaining
        for entry in islice(entries, remaining - slots):
            remaining -= 1
            if eligible(entry.name):
                yield entry.name

    def visit(parent, name):
        if not eligible(name):
            return False
        result["scanned"] += 1
        try:
            removed = _remove_old(parent, name, now - 14 * 86400)
        except OSError:  # keep: 单档损坏只记本档错误，游标照常推进。
            result["errors"] += 1
            return False
        result["removed"] += removed
        return bool(removed)

    with _directory(root, "display_archives") as base:
        while pending:
            shard = min(pending)
            slots = maximum - result["scanned"]
            try:
                with _directory(base, shard) if shard else nullcontext(base) as parent:
                    if page is None and remaining > slots:
                        with os.scandir(parent) as entries:
                            window = nsmallest(slots, ordered(entries))
                        if remaining > slots:
                            for name in window:
                                visit(parent, name)
                            if result["scanned"] == maximum:
                                return {"bucket": shard, "after": window[-1]}
                        else:
                            page = {}
                    if page is not None or remaining <= slots:
                        # 探测已用掉的目录项也计费。下一拍从原生续点继续，不再重读已排序的前缀。
                        _, point, done = directory_page(
                            parent, (), page or {}, min(remaining, 128), visit=visit,
                            open_directory=lambda fd, parts, *, require_dir_fd: os.dup(fd),
                            should_yield=lambda: result["scanned"] >= maximum,
                        )
                        remaining -= point.get("last_scanned", 0)
                        if not done:
                            return {"bucket": bucket, "after": after, "folders": sorted(pending), "page": point}
            except (OSError, ValueError, OverflowError):  # keep: 桶无法安全进入或续点损坏记错，继续其它桶。
                result["errors"] += 1
            pending.remove(shard)
            if page is not None:
                page = {}
    return {}


def maintain_display_archives_lane(request) -> dict:
    from ..memory_store.retention_scan import _load_policy
    from ..user_space.storage_lanes import owner_conversation_roots, validate_lane_receipt

    empty = {"cursor": request.cursor, "complete": True, "items": 0, "bytes": 0}
    if request.legal_hold:
        return validate_lane_receipt({**empty, "deferred_reason": "legal_hold"})
    if os.name == "nt":
        return validate_lane_receipt({**empty, "cursor": {}, "deferred_reason": "posix_only"})

    roots = sorted(str(root) for root in owner_conversation_roots(request.home))
    after = request.cursor.get("root", "")
    if not isinstance(after, str):
        after = ""
    index = next((index for index, root in enumerate(roots) if root >= after), len(roots))
    if index == len(roots):
        return validate_lane_receipt({**empty, "cursor": {}})
    root = roots[index]
    cursor = request.cursor if root == after else {}
    following = {"root": roots[index + 1], "bucket": "", "after": ""} if index + 1 < len(roots) else {}
    result = dict(scanned=0, removed=0, errors=0)
    maximum = max(1, min(128, request.budget.max_items or 128))
    if any(os.path.lexists(Path(root) / name) for name in ("display_days", "display_archives", _CURSOR_FILE)):
        policy, error = _load_policy(request.home.owner_retention_json)
        if error is not None:
            return validate_lane_receipt({
                **empty, "complete": False, "deferred_reason": "retention_not_safe",
                "errors": [{"code": error.error_code, "path": request.home.owner_retention_json.name}],
            })
        if policy.legal_hold or policy.legal_hold_task_ids:
            return validate_lane_receipt({**empty, "deferred_reason": "legal_hold"})
        if not policy.maintenance_enabled:
            return validate_lane_receipt({**empty, "deferred_reason": "maintenance_disabled"})

        def sweep():
            owner = request.home.owner_home_dir
            try:
                fd = open_directory_beneath(owner, Path(root).relative_to(owner).parts, require_dir_fd=True)
                try:
                    return _sweep(fd, cursor, request.now, maximum, result)
                finally:
                    os.close(fd)
            except FileNotFoundError:  # absent: 新会话不再创建旧归档根。
                return {}
            except OSError:  # keep: 无法安全访问的旧根留待下轮，记录通道错误。
                result["errors"] += 1
                return {}

        if progress := request.run_write(sweep):
            following = {"root": root, **progress}
    errors = []
    if result["errors"]:
        relative = Path(root).relative_to(request.home.owner_home_dir)
        errors.append({"code": "display_archive_errors", "path": str(relative)})
    return validate_lane_receipt({
        "cursor": following, "complete": not following,
        "items": result["scanned"], "bytes": 0, "deleted_items": result["removed"],
        "errors": errors, "backlog": int(bool(following)),
    })
