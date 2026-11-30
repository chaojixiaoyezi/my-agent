# LLM: 通道入口及审计组准入检查结构化身份；旧绑定账只读、nofollow、有界，坏源失败关闭。
# 模块用途: 统一普通本地用户纯Web通道和历史IM绑定的入组限制。
from __future__ import annotations

import json
import os
from pathlib import Path

from ..common.nofollow_fs import open_directory_beneath, read_bytes_beneath
from ..common.path_segments import safe_path_segment
from ..plugin_host.errors import HostAPIError
from .provider_identity_projection import read_provider_identity_projection

# 通道身份来源目录允许收集的绑定文件数量上限。
_MAX_BINDING_FILES = 128
# 规范身份链接账仍使用原有界快照。
_MAX_BINDING_BYTES = 16 * 1024 * 1024


# LLM: identity由宿主resolver或provider记录提供；普通local/user任何非web入口均403，无IO。
# 函数用途: 在绑定和使用旧绑定之前拒绝受管账号进入IM通道。
def require_local_user_channel(identity, channel: str) -> None:
    if isinstance(identity, str):
        managed = identity.startswith("local/") and identity != "local/main"
    else:
        managed = identity.provider == "local" and identity.owner_kind != "main"
    if managed and channel != "web":
        raise HostAPIError("MANAGED_USER_WEB_ONLY_CHANNEL_RESTRICTED", 403,
                           message="受管本地账号仅允许通过Web访问，不能绑定或使用IM通道。")


# LLM: 只列原provider索引目录，不创建目录/锁、不跟随链接；非索引名早退，索引数量和已见文件消失仍硬拒。
# 函数用途: 浅层遍历并有界收集provider账本，缺目录表示没有这类历史记录。
def _provider_binding_names(root: Path) -> list[str]:
    try:
        descriptor = open_directory_beneath(root, ("identity", "provider_identity"))
    except FileNotFoundError:
        return []
    try:
        paths = []
        with os.scandir(descriptor) as entries:
            for entry in entries:
                if not entry.name.endswith(".jsonl"):
                    continue
                paths.append(entry.name.removesuffix(".jsonl"))
                if len(paths) > _MAX_BINDING_FILES:
                    raise ValueError("identity binding file limit")
        return sorted(paths)
    finally:
        os.close(descriptor)


def _current_linked_bindings(data: bytes) -> list[dict]:
    """规范链接必须先核验全部行，再按原三字段折叠最新状态。"""
    latest = {}
    keys = ("canonical_user_id", "provider", "provider_subject_id")
    for line in data.decode("utf-8").split("\n"):
        if not line.strip():
            continue
        row = json.loads(line)
        _validate_linked_binding(row)
        latest[tuple(row[key] for key in keys)] = row
    return list(latest.values())


def _validate_linked_binding(row: dict) -> None:
    required = ("provider", "provider_subject_id", "owner_id", "canonical_user_id")
    if not isinstance(row, dict) or any(not isinstance(row.get(key), str) or not row[key] for key in required):
        raise ValueError("invalid identity binding")
    for key in required:
        parts = row[key].split("/") if key == "owner_id" else (row[key],)
        if any(not part or safe_path_segment(part) != part for part in parts):
            raise ValueError("noncanonical identity binding")
    if row.get("status", "active") not in {"active", "revoked", "inactive", "disabled"}:
        raise ValueError("unknown identity binding status")


def _reject_historical_im_binding() -> None:
    raise HostAPIError("MANAGED_USER_WEB_ONLY_CHANNEL_RESTRICTED", 409,
        message="已有IM身份绑定的普通本地账号不能加入审计组。")


def reject_if_local_user_has_im_binding(root: Path, user_id: str) -> None:
    """按来源复核历史绑定，provider 账的扩展状态字段不提供解绑权限。"""
    qualified_id = f"local/{user_id}"
    try:
        for provider in _provider_binding_names(root):
            projection = read_provider_identity_projection(root, provider)
            if not projection.present:
                raise ValueError("provider identity binding ledger disappeared")
            if projection.errors:
                issue = projection.errors[0]
                raise ValueError(f"provider identity binding ledger {issue['code']} at line {issue['line_number']}")
            if projection.subjects_for_owner_id(qualified_id):
                _reject_historical_im_binding()
            for subject in projection.subjects_for_owner_id(user_id):
                row = projection.latest(subject)
                if row["provider"] == "local" and row.get("owner_kind", "user") == "user":
                    _reject_historical_im_binding()

        data = read_bytes_beneath(root, ("identity", "linked_identities.jsonl"), max_bytes=_MAX_BINDING_BYTES)
        if data is not None:
            for row in _current_linked_bindings(data):
                if row.get("status", "active") == "active" and row["owner_id"] in (qualified_id, user_id):
                    _reject_historical_im_binding()
    except HostAPIError:
        raise
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        raise HostAPIError("STORE_UNAVAILABLE", 503) from exc
