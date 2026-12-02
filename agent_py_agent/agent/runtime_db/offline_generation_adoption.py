# LLM: 停写升级边界的冷 owner runtime.db 代际接管；复用 owner 路径规则、no-follow 枚举、R1 索引存在性查询与原子升代。
#   空库与纯内联库保持原代际（零写入）；单个 owner 忙、未来代际、枚举不完整或中途退出均不宣称成功，
#   且持久记录部分接管事实，防止旧版本在半采用状态下恢复服务，重试可继续收敛。
# 模块用途: 在私有发行离线升级切换 current 前，对全量 owner 运行库完成安全核对与 tool_result_blob.v1 代际接管。

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import sqlite3
import stat
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..common.json_io import write_private_json_file_atomic
from ..common.nofollow_fs import NoFollowPathError, open_directory_beneath
from ..common.path_segments import safe_path_segment
from ..contracts.optimization_contracts import StoreSchemaNewerError
from ..io import sqlite_probe
from ..io.sqlite_pool import open_budgeted_sqlite
from ..user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from .recovery_guard import (
    RuntimeDatabaseDeferred,
    runtime_db_generation_guard,
    runtime_db_recovery_pending,
)
from .schema import (
    RUNTIME_DB_FILENAME,
    RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS,
    SALVAGE_REQUEST_SUFFIX,
    TOOL_RESULT_BLOB_GENERATION_OWNER,
    TOOL_RESULT_BLOB_GENERATION_OWNER_KEY,
    TOOL_RESULT_BLOB_PRIOR_GENERATION_KEY,
    adopt_tool_result_blob_generation_in_tx,
    has_live_tool_result_blobs,
    read_runtime_schema_generation,
    runtime_db_path,
)

ADOPTION_RECEIPT_SCHEMA = "my-agent.runtime-db-generation-adoption.v1"
ADOPTION_RECEIPT_FILENAME = ".runtime-db-generation-adoption.json"
_PRIOR_GENERATIONS = frozenset({"absent", "0", "1"})


@dataclass(frozen=True)
class RuntimeDbAdoptionTarget:
    """单个待核对或待接管的 runtime.db 目标。"""

    owner: str
    owner_home: Path
    db_path: Path
    scope: str


class _AdoptionFailure(Exception):
    """内部结构化拒绝载体，统一映射到已登记的 ERROR_CONTRACTS 错误码。"""

    def __init__(self, error_code: str, next_action: str, *, reason: str = "") -> None:
        super().__init__(next_action)
        self.error_code = error_code
        self.next_action = next_action
        self.reason = reason or error_code.lower()


class RuntimeGenerationAdoptionError(ValueError):
    """升级前 runtime.db 代际覆盖核对或接管未完成时抛出的结构化异常。"""

    def __init__(self, message: str, *, receipt: dict[str, Any], half_adopted: bool = False) -> None:
        super().__init__(message)
        self.receipt = receipt
        self.error_code = str(receipt.get("error_code") or "STORE_UNAVAILABLE")
        self.half_adopted = bool(half_adopted)


# 模块级缓存解释器目录描述符能力，避免每次调用在函数体内查询 os.supports_dir_fd。
_DIR_FD_SUPPORTED = (
    os.name != "nt"
    and os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.listdir in getattr(os, "supports_dir_fd", {os.listdir})
    and bool(getattr(os, "O_NOFOLLOW", 0))
    and bool(getattr(os, "O_DIRECTORY", 0))
)


def _supports_dir_fd() -> bool:
    return _DIR_FD_SUPPORTED


def _lstat_optional(path: Path | str) -> os.stat_result | None:
    """用 os.lstat 检查可选路径是否存在；仅 ENOENT 返回 None，保留 EACCES 等真实错误。"""
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _open_dir_nofollow(root: Path, parts: tuple[str, ...]) -> int | None:
    if not _supports_dir_fd():
        cur = Path(root).expanduser()
        info = os.lstat(cur)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise NoFollowPathError("root is symlink or not directory")
        for part in parts:
            cur = cur / part
            info = os.lstat(cur)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise NoFollowPathError(f"component is symlink or not directory: {cur}")
        os.listdir(cur)
        return None
    return open_directory_beneath(root, parts, require_dir_fd=True)


def _scan_dir_children(root: Path, parts: tuple[str, ...], label: str) -> list[str]:
    """不跟随链接列出规范目录的子目录名，遇符号链接、非目录或不可读立即失败关闭。"""
    try:
        descriptor = _open_dir_nofollow(root, parts)
    except FileNotFoundError:
        return []
    except NoFollowPathError as exc:
        raise _AdoptionFailure(
            "PATH_SYMLINK_ESCAPE_BLOCKED",
            f"目录 {label} 包含符号链接或非目录组件，已阻止升级。",
            reason="symlink_or_nondir",
        ) from exc
    except PermissionError as exc:
        raise _AdoptionFailure(
            "OWNER_SCOPE_UNAVAILABLE",
            f"目录 {label} 无读取权限，无法完成 owner 完整枚举。",
            reason="enumeration_unreadable",
        ) from exc
    except OSError as exc:
        raise _AdoptionFailure(
            "OWNER_SCOPE_UNAVAILABLE",
            f"目录 {label} 读取失败（{type(exc).__name__}），无法完成 owner 完整枚举。",
            reason="enumeration_error",
        ) from exc

    children: list[str] = []
    try:
        names = sorted(os.listdir(descriptor if descriptor is not None else root.joinpath(*parts)))
        for name in names:
            if descriptor is not None:
                st = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            else:
                st = os.lstat(root.joinpath(*parts, name))
            if stat.S_ISLNK(st.st_mode):
                raise _AdoptionFailure(
                    "PATH_SYMLINK_ESCAPE_BLOCKED",
                    f"发现符号链接条目 {label}/{name}，已拒绝枚举。",
                    reason="symlink_entry",
                )
            if name == ".DS_Store" and stat.S_ISREG(st.st_mode):
                continue
            if not stat.S_ISDIR(st.st_mode):
                raise _AdoptionFailure(
                    "OWNER_SCOPE_UNAVAILABLE",
                    f"owner 命名空间 {label}/{name} 不是有效目录，无法确认枚举完整性。",
                    reason="unexpected_nondir_entry",
                )
            children.append(name)
    except _AdoptionFailure:
        raise
    except (OSError, ValueError) as exc:
        raise _AdoptionFailure(
            "OWNER_SCOPE_UNAVAILABLE",
            f"枚举目录 {label} 失败（{type(exc).__name__}），已阻止升级。",
            reason="enumeration_error",
        ) from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
    return children


def _append_owner_targets(
    targets: list[RuntimeDbAdoptionTarget],
    seen_dbs: set[Path],
    *,
    owner_label: str,
    owner_home: Path,
    scope: str,
) -> None:
    canonical_db = runtime_db_path(owner_home)
    canonical_key = canonical_db.resolve(strict=False)
    if canonical_key not in seen_dbs:
        seen_dbs.add(canonical_key)
        targets.append(
            RuntimeDbAdoptionTarget(
                owner=owner_label,
                owner_home=owner_home,
                db_path=canonical_db,
                scope=scope,
            )
        )
    # 兼容个别历史 owner home 下的 data/runtime.db 与 workspace/runtime/workspaces/*/runtime.db
    legacy_data_db = owner_home / "data" / RUNTIME_DB_FILENAME
    if _lstat_optional(legacy_data_db) is not None:
        data_key = legacy_data_db.resolve(strict=False)
        if data_key not in seen_dbs:
            seen_dbs.add(data_key)
            targets.append(
                RuntimeDbAdoptionTarget(
                    owner=f"{owner_label}/data",
                    owner_home=owner_home / "data",
                    db_path=legacy_data_db,
                    scope="legacy_data",
                )
            )
    ws_parent = owner_home / "workspace" / "runtime" / "workspaces"
    if _lstat_optional(ws_parent) is not None:
        scopes = _scan_dir_children(
            owner_home,
            ("workspace", "runtime", "workspaces"),
            f"{owner_label}/workspace/runtime/workspaces",
        )
        for ws_name in scopes:
            ws_dir = ws_parent / ws_name
            ws_db = ws_dir / RUNTIME_DB_FILENAME
            if _lstat_optional(ws_db) is not None:
                ws_key = ws_db.resolve(strict=False)
                if ws_key not in seen_dbs:
                    seen_dbs.add(ws_key)
                    targets.append(
                        RuntimeDbAdoptionTarget(
                            owner=f"{owner_label}/ws:{ws_name}",
                            owner_home=ws_dir,
                            db_path=ws_db,
                            scope="workspace",
                        )
                    )


def discover_runtime_db_targets(
    home_root: Path,
    *,
    primary_identity: OwnerIdentity | None = None,
) -> list[RuntimeDbAdoptionTarget]:
    """按产品 owner 路径规则严格枚举基础与全部本地/通道用户/群组运行库目标。"""
    raw_str = str(home_root)
    if not raw_str or "\x00" in raw_str:
        raise _AdoptionFailure("PATH_INVALID", "数据根目录路径无效。")
    try:
        root_fd = _open_dir_nofollow(home_root, ())
        if root_fd is not None:
            os.close(root_fd)
    except FileNotFoundError:
        return []
    except NoFollowPathError as exc:
        raise _AdoptionFailure(
            "PATH_SYMLINK_ESCAPE_BLOCKED",
            f"数据根目录 {home_root} 不是安全的真实普通目录。",
            reason="root_symlink",
        ) from exc
    except PermissionError as exc:
        raise _AdoptionFailure(
            "OWNER_SCOPE_UNAVAILABLE",
            f"数据根目录 {home_root} 或其父目录无访问权限（{type(exc).__name__}，errno={exc.errno}），无法验证运行库。",
            reason="root_permission_denied",
        ) from exc
    except OSError as exc:
        raise _AdoptionFailure(
            "OWNER_SCOPE_UNAVAILABLE",
            f"无法安全访问数据根目录 {home_root}（{type(exc).__name__}，errno={exc.errno}）。",
            reason="root_unreadable",
        ) from exc

    targets: list[RuntimeDbAdoptionTarget] = []
    seen_dbs: set[Path] = set()

    # 若历史部署在数据根目录直放了 runtime.db，同样纳入代际核对。
    root_direct_db = runtime_db_path(home_root)
    if _lstat_optional(root_direct_db) is not None:
        seen_dbs.add(root_direct_db.resolve(strict=False))
        targets.append(
            RuntimeDbAdoptionTarget(
                owner="base",
                owner_home=home_root,
                db_path=root_direct_db,
                scope="base",
            )
        )

    # 先登记配置主 owner（如有）与默认 local/main，确保基础运行库必被核对。
    if primary_identity is not None:
        primary_home = resolve_owner_home(home_root, primary_identity).home_dir
        if _lstat_optional(primary_home) is not None:
            _append_owner_targets(
                targets,
                seen_dbs,
                owner_label=f"{primary_identity.provider}/{primary_identity.owner_kind}/{primary_identity.owner_id}",
                owner_home=primary_home,
                scope="primary",
            )
    main_home = resolve_owner_home(home_root, OwnerIdentity.local_main()).home_dir
    if _lstat_optional(main_home) is not None:
        _append_owner_targets(
            targets,
            seen_dbs,
            owner_label="local/main",
            owner_home=main_home,
            scope="primary",
        )

    owners_namespaces = _scan_dir_children(home_root, ("owners",), "owners")
    for ns in owners_namespaces:
        if ns not in {"local", "providers"}:
            raise _AdoptionFailure(
                "OWNER_SCOPE_UNAVAILABLE",
                f"owners 下存在未识别的命名空间 {ns}，无法确认完整枚举。",
                reason="unknown_owner_namespace",
            )

    if "local" in owners_namespaces:
        for entry in _scan_dir_children(home_root, ("owners", "local"), "owners/local"):
            if entry == ".my-agent-runtime":
                continue
            if entry == "main":
                owner_home = resolve_owner_home(home_root, OwnerIdentity.local_main()).home_dir
                _append_owner_targets(targets, seen_dbs, owner_label="local/main", owner_home=owner_home, scope="primary")
                continue
            if entry == "users":
                legacy_users_dir = home_root / "owners" / "local" / "users"
                if _lstat_optional(runtime_db_path(legacy_users_dir)) is not None:
                    _append_owner_targets(
                        targets, seen_dbs, owner_label="local/users", owner_home=legacy_users_dir, scope="owner"
                    )
                for uid in _scan_dir_children(home_root, ("owners", "local", "users"), "owners/local/users"):
                    try:
                        ident = OwnerIdentity.local_user(uid)
                    except ValueError as exc:
                        raise _AdoptionFailure(
                            "OWNER_SCOPE_UNAVAILABLE",
                            f"owners/local/users/{uid} 不是合法的本地用户标识。",
                            reason="invalid_owner_segment",
                        ) from exc
                    if ident.owner_id != uid:
                        raise _AdoptionFailure(
                            "OWNER_SCOPE_UNAVAILABLE",
                            f"owners/local/users/{uid} 命名不规范。",
                            reason="invalid_owner_segment",
                        )
                    _append_owner_targets(
                        targets,
                        seen_dbs,
                        owner_label=f"local/users/{uid}",
                        owner_home=legacy_users_dir / uid,
                        scope="owner",
                    )
                continue
            try:
                ident = OwnerIdentity.local_user(entry)
            except ValueError as exc:
                raise _AdoptionFailure(
                    "OWNER_SCOPE_UNAVAILABLE",
                    f"owners/local/{entry} 不是合法的本地用户标识。",
                    reason="invalid_owner_segment",
                ) from exc
            if ident.owner_id != entry:
                raise _AdoptionFailure(
                    "OWNER_SCOPE_UNAVAILABLE",
                    f"owners/local/{entry} 命名不规范。",
                    reason="invalid_owner_segment",
                )
            owner_home = resolve_owner_home(home_root, ident).home_dir
            _append_owner_targets(
                targets, seen_dbs, owner_label=f"local/{entry}", owner_home=owner_home, scope="owner"
            )

    if "providers" in owners_namespaces:
        for provider in _scan_dir_children(home_root, ("owners", "providers"), "owners/providers"):
            try:
                safe_provider = safe_path_segment(provider)
            except ValueError as exc:
                raise _AdoptionFailure(
                    "OWNER_SCOPE_UNAVAILABLE",
                    f"owners/providers/{provider} 不是合法的通道名称。",
                    reason="invalid_owner_segment",
                ) from exc
            if safe_provider != provider:
                raise _AdoptionFailure(
                    "OWNER_SCOPE_UNAVAILABLE",
                    f"owners/providers/{provider} 命名不规范。",
                    reason="invalid_owner_segment",
                )
            for bucket in _scan_dir_children(
                home_root, ("owners", "providers", provider), f"owners/providers/{provider}"
            ):
                if bucket == ".my-agent-runtime":
                    continue
                if bucket not in {"users", "groups"}:
                    raise _AdoptionFailure(
                        "OWNER_SCOPE_UNAVAILABLE",
                        f"owners/providers/{provider} 下存在未知桶目录 {bucket}，已拒绝不完整枚举。",
                        reason="unknown_provider_bucket",
                    )
                for uid in _scan_dir_children(
                    home_root,
                    ("owners", "providers", provider, bucket),
                    f"owners/providers/{provider}/{bucket}",
                ):
                    if uid == ".my-agent-runtime":
                        continue
                    try:
                        ident = (
                            OwnerIdentity.provider_user(provider, uid)
                            if bucket == "users"
                            else OwnerIdentity.provider_group(provider, uid)
                        )
                    except ValueError as exc:
                        raise _AdoptionFailure(
                            "OWNER_SCOPE_UNAVAILABLE",
                            f"owners/providers/{provider}/{bucket}/{uid} 标识无效。",
                            reason="invalid_owner_segment",
                        ) from exc
                    if ident.provider != provider or ident.owner_id != uid:
                        raise _AdoptionFailure(
                            "OWNER_SCOPE_UNAVAILABLE",
                            f"owners/providers/{provider}/{bucket}/{uid} 命名不规范。",
                            reason="invalid_owner_segment",
                        )
                    # 保留实际目录路径以覆盖历史遗留 owners/providers/local/users/<uid>
                    actual_home = home_root / "owners" / "providers" / provider / bucket / uid
                    _append_owner_targets(
                        targets,
                        seen_dbs,
                        owner_label=f"providers/{provider}/{bucket}/{uid}",
                        owner_home=actual_home,
                        scope="owner",
                    )

    return sorted(targets, key=lambda item: (item.owner, str(item.db_path)))


def _probe_wal_shm_unlocked(db_path: Path) -> None:
    if os.name == "nt":
        return
    shm_path = Path(f"{db_path}-shm")
    if _lstat_optional(shm_path) is None:
        return
    if not os.access(shm_path, os.R_OK | os.W_OK):
        return
    descriptor = os.open(shm_path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    try:
        fcntl.lockf(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB, 16, 120)
    finally:
        os.close(descriptor)


def _sqlite_is_busy(exc: sqlite3.Error) -> bool:
    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
        return True
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _sqlite_is_corrupt(exc: sqlite3.Error) -> bool:
    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    if code in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
        return True
    msg = str(exc).lower()
    return "not a database" in msg or "malformed" in msg or "corrupt" in msg


def _verify_db_target_files(target: RuntimeDbAdoptionTarget) -> bool:
    """校验 owner 目录与 runtime.db（及 sidecar）安全性；返回 True 表示库存在，False 表示缺失。"""
    db_path = target.db_path
    owner_home = target.owner_home
    try:
        dir_fd = _open_dir_nofollow(owner_home, ())
    except FileNotFoundError as exc:
        raise _AdoptionFailure(
            "OWNER_SCOPE_UNAVAILABLE",
            f"owner 目录不存在: {target.owner}",
            reason="owner_home_missing",
        ) from exc
    except NoFollowPathError as exc:
        raise _AdoptionFailure(
            "PATH_SYMLINK_ESCAPE_BLOCKED",
            f"owner 目录包含符号链接或非目录: {target.owner}",
            reason="unsafe_path_symlink",
        ) from exc
    except OSError as exc:
        raise _AdoptionFailure(
            "OWNER_SCOPE_UNAVAILABLE",
            f"无法安全打开 owner 目录 {target.owner}（{type(exc).__name__}）。",
            reason="owner_home_unreadable",
        ) from exc

    try:
        try:
            if dir_fd is not None:
                db_stat = os.stat(db_path.name, dir_fd=dir_fd, follow_symlinks=False)
            else:
                db_stat = os.lstat(db_path)
        except FileNotFoundError:
            if _lstat_optional(f"{db_path}{SALVAGE_REQUEST_SUFFIX}") is not None:
                raise _AdoptionFailure(
                    "RUNTIME_DB_RECOVERY_REQUIRED",
                    f"owner {target.owner} 缺少 runtime.db 但存在未完成的损坏抢救标记。",
                    reason="salvage_request_present",
                ) from None
            if runtime_db_recovery_pending(db_path):
                raise _AdoptionFailure(
                    "RUNTIME_DB_RECOVERY_DEFERRED",
                    f"owner {target.owner} 存在未完成的数据库恢复意图，请先完成恢复再升级。",
                    reason="recovery_pending",
                ) from None
            return False
        except OSError as exc:
            raise _AdoptionFailure(
                "STORE_UNAVAILABLE",
                f"无法读取 {target.owner} 的 runtime.db 元数据（{type(exc).__name__}）。",
                reason="stat_failed",
            ) from exc

        if stat.S_ISLNK(db_stat.st_mode) or not stat.S_ISREG(db_stat.st_mode) or db_stat.st_nlink != 1:
            raise _AdoptionFailure(
                "PATH_SYMLINK_ESCAPE_BLOCKED",
                f"{target.owner} 的 runtime.db 不是单链接普通文件。",
                reason="unsafe_db_file",
            )
        if os.name != "nt" and hasattr(os, "geteuid") and db_stat.st_uid != os.geteuid():
            raise _AdoptionFailure(
                "OWNER_MISMATCH",
                f"{target.owner} 的 runtime.db 不属于当前执行账户。",
                reason="owner_uid_mismatch",
            )
    finally:
        if dir_fd is not None:
            os.close(dir_fd)

    try:
        sqlite_probe.require_plain_sqlite_files(db_path, beneath=owner_home)
    except (ValueError, OSError) as exc:
        raise _AdoptionFailure(
            "PATH_SYMLINK_ESCAPE_BLOCKED",
            f"{target.owner} 的 runtime.db 或 WAL/SHM/journal 侧文件包含符号链接或异常硬链接。",
            reason="unsafe_sidecar_file",
        ) from exc

    if _lstat_optional(f"{db_path}{SALVAGE_REQUEST_SUFFIX}") is not None:
        raise _AdoptionFailure(
            "RUNTIME_DB_RECOVERY_REQUIRED",
            f"owner {target.owner} 的 runtime.db 存在损坏抢救标记，请先离线抢救后再升级。",
            reason="salvage_request_present",
        )
    if runtime_db_recovery_pending(db_path):
        raise _AdoptionFailure(
            "RUNTIME_DB_RECOVERY_DEFERRED",
            f"owner {target.owner} 的 runtime.db 存在未完成的恢复意图，请先处理恢复后再升级。",
            reason="recovery_pending",
        )
    return True


def _read_blob_metadata_headers(conn: sqlite3.Connection) -> tuple[str | None, str | None]:
    rows = conn.execute(
        "SELECT key, value FROM metadata WHERE key IN (?, ?)",
        (TOOL_RESULT_BLOB_GENERATION_OWNER_KEY, TOOL_RESULT_BLOB_PRIOR_GENERATION_KEY),
    ).fetchall()
    mapping = {str(row[0]): str(row[1]) for row in rows}
    return mapping.get(TOOL_RESULT_BLOB_GENERATION_OWNER_KEY), mapping.get(TOOL_RESULT_BLOB_PRIOR_GENERATION_KEY)


def _validate_blob_metadata_headers(owner_meta: str | None, prior_meta: str | None) -> None:
    if owner_meta is not None and owner_meta != TOOL_RESULT_BLOB_GENERATION_OWNER:
        raise _AdoptionFailure(
            "RUNTIME_DB_RECOVERY_REQUIRED",
            f"runtime.db 的代际归属标记为 {owner_meta}，与 tool_result_blob.v1 冲突。",
            reason="generation_owner_mismatch",
        )
    if prior_meta is not None and prior_meta not in _PRIOR_GENERATIONS:
        raise _AdoptionFailure(
            "RUNTIME_DB_RECOVERY_REQUIRED",
            "runtime.db 的 tool_result_blob_prior_schema_generation 记录无效。",
            reason="prior_generation_invalid",
        )


def _map_sqlite_or_os_error(exc: BaseException, target: RuntimeDbAdoptionTarget) -> _AdoptionFailure:
    if isinstance(exc, _AdoptionFailure):
        return exc
    if isinstance(exc, StoreSchemaNewerError):
        return _AdoptionFailure(
            "STORE_SCHEMA_NEWER",
            f"owner {target.owner} 的 runtime.db 代际高于当前版本支持上限，无法降级或覆盖。",
            reason="future_schema_generation",
        )
    if isinstance(exc, RuntimeDatabaseDeferred):
        code = "RUNTIME_DB_RECOVERY_DEFERRED"
        return _AdoptionFailure(
            code,
            f"owner {target.owner} 的 runtime.db 正被活跃写者或恢复锁定（{exc.reason}），请停写后重试。",
            reason=exc.reason or "active_writer_present",
        )
    if isinstance(exc, BlockingIOError):
        return _AdoptionFailure(
            "RUNTIME_DB_RECOVERY_DEFERRED",
            f"owner {target.owner} 的 runtime.db 仍持有文件锁，请先停止对应读写进程后重试。",
            reason="active_writer_present",
        )
    if isinstance(exc, sqlite3.Error):
        if _sqlite_is_busy(exc):
            return _AdoptionFailure(
                "RUNTIME_DB_RECOVERY_DEFERRED",
                f"owner {target.owner} 的 runtime.db 正忙或被外部锁占用，请停写后重试。",
                reason="sqlite_busy",
            )
        if _sqlite_is_corrupt(exc):
            return _AdoptionFailure(
                "RUNTIME_DB_RECOVERY_REQUIRED",
                f"owner {target.owner} 的 runtime.db 结构损坏或不是有效数据库，请先离线抢救。",
                reason="sqlite_corrupt",
            )
        return _AdoptionFailure(
            "STORE_UNAVAILABLE",
            f"owner {target.owner} 的 runtime.db 打开失败（{getattr(exc, 'sqlite_errorname', None) or type(exc).__name__}）。",
            reason="sqlite_error",
        )
    if isinstance(exc, ValueError):
        if str(exc) == "STORE_SCHEMA_INVALID":
            return _AdoptionFailure(
                "RUNTIME_DB_RECOVERY_REQUIRED",
                f"owner {target.owner} 的 runtime.db metadata.schema_generation 非有效整数。",
                reason="store_schema_invalid",
            )
        return _AdoptionFailure(
            "STORE_UNAVAILABLE",
            f"owner {target.owner} 校验失败（{exc}）。",
            reason="validation_error",
        )
    if isinstance(exc, OSError):
        if getattr(exc, "errno", None) in {errno.EAGAIN, errno.EACCES if os.name == "nt" else -1}:
            return _AdoptionFailure(
                "RUNTIME_DB_RECOVERY_DEFERRED",
                f"owner {target.owner} 文件锁繁忙，请重试。",
                reason="io_busy",
            )
        return _AdoptionFailure(
            "STORE_UNAVAILABLE",
            f"owner {target.owner} 文件系统操作失败（{type(exc).__name__}）。",
            reason="io_error",
        )
    return _AdoptionFailure(
        "INTERNAL_ERROR",
        f"owner {target.owner} 出现未预期错误（{type(exc).__name__}）。",
        reason="unexpected_error",
    )


def _owner_record(
    target: RuntimeDbAdoptionTarget,
    *,
    status: str,
    reason: str,
    effect_outcome: str = "not_started",
    prior_generation: str | None = None,
    generation: int | None = None,
    has_live_blobs: bool = False,
    error_code: str = "",
    next_action: str = "",
) -> dict[str, Any]:
    return {
        "owner": target.owner,
        "owner_home": str(target.owner_home),
        "db_path": str(target.db_path),
        "scope": target.scope,
        "status": status,
        "reason": reason,
        "effect_outcome": effect_outcome,
        "prior_generation": prior_generation,
        "generation": generation,
        "has_live_blobs": bool(has_live_blobs),
        "error_code": error_code,
        "next_action": next_action,
    }


def _inspect_target(target: RuntimeDbAdoptionTarget) -> tuple[dict[str, Any], bool]:
    """只读预检单个目标，不修改任何数据库内容；返回 (owner_record, needs_adoption)。"""
    try:
        exists = _verify_db_target_files(target)
        if not exists:
            return (
                _owner_record(
                    target,
                    status="missing",
                    reason="runtime_db_missing",
                    effect_outcome="not_started",
                ),
                False,
            )
        db_path = target.db_path
        with ExitStack() as stack:
            stack.enter_context(runtime_db_generation_guard(db_path, exclusive=True, create_intent=False))
            with sqlite_probe.sqlite_connections_locked_out(db_path):
                pass
            _probe_wal_shm_unlocked(db_path)

            wal_without_shm = (
                _lstat_optional(f"{db_path}-wal") is not None
                and _lstat_optional(f"{db_path}-shm") is None
            )
            if wal_without_shm:
                conn_ctx = closing(
                    open_budgeted_sqlite(
                        db_path,
                        db_path.as_uri() + "?mode=rw",
                        uri=True,
                        timeout=0.0,
                        isolation_level=None,
                    )
                )
            else:
                conn_ctx = closing(
                    open_budgeted_sqlite(
                        db_path,
                        db_path.as_uri() + "?mode=ro",
                        uri=True,
                        timeout=0.0,
                    )
                )
            with conn_ctx as conn:
                conn.execute("PRAGMA busy_timeout=0")
                if not wal_without_shm:
                    conn.execute("PRAGMA query_only=ON")
                has_tables = conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is not None
                if not has_tables:
                    return (
                        _owner_record(
                            target,
                            status="verified",
                            reason="empty_database",
                            effect_outcome="not_started",
                            prior_generation=None,
                            generation=None,
                            has_live_blobs=False,
                        ),
                        False,
                    )
                metadata_present, generation, raw_value = read_runtime_schema_generation(conn)
                has_blobs = has_live_tool_result_blobs(conn)
                if not metadata_present:
                    if has_blobs:
                        raise _AdoptionFailure(
                            "RUNTIME_DB_RECOVERY_REQUIRED",
                            f"owner {target.owner} 存在外置引用表但缺少 metadata 表。",
                            reason="metadata_missing_with_blobs",
                        )
                    return (
                        _owner_record(
                            target,
                            status="verified",
                            reason="no_metadata_no_blobs",
                            effect_outcome="not_started",
                            prior_generation=None,
                            generation=None,
                            has_live_blobs=False,
                        ),
                        False,
                    )
                owner_meta, prior_meta = _read_blob_metadata_headers(conn)
                _validate_blob_metadata_headers(owner_meta, prior_meta)
                effective_prior = prior_meta if prior_meta is not None else ("absent" if raw_value is None else str(generation))
                if generation >= RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS:
                    return (
                        _owner_record(
                            target,
                            status="verified",
                            reason="already_generation_2",
                            effect_outcome="not_started",
                            prior_generation=effective_prior,
                            generation=generation,
                            has_live_blobs=has_blobs,
                        ),
                        False,
                    )
                if not has_blobs:
                    return (
                        _owner_record(
                            target,
                            status="verified",
                            reason="inline_or_empty_preserved",
                            effect_outcome="not_started",
                            prior_generation=effective_prior,
                            generation=generation,
                            has_live_blobs=False,
                        ),
                        False,
                    )
                return (
                    _owner_record(
                        target,
                        status="pending_adoption",
                        reason="unfenced_tool_result_blobs",
                        effect_outcome="not_started",
                        prior_generation=effective_prior,
                        generation=generation,
                        has_live_blobs=True,
                    ),
                    True,
                )
    except Exception as exc:
        failure = _map_sqlite_or_os_error(exc, target)
        return (
            _owner_record(
                target,
                status="refused",
                reason=failure.reason,
                effect_outcome="not_started",
                error_code=failure.error_code,
                next_action=failure.next_action,
            ),
            False,
        )


def _adopt_target(target: RuntimeDbAdoptionTarget) -> dict[str, Any]:
    """在独占锁与 BEGIN IMMEDIATE 写事务内对单个目标执行 R1 原子代际标记。"""
    exists = _verify_db_target_files(target)
    if not exists:
        return _owner_record(
            target,
            status="missing",
            reason="runtime_db_missing",
            effect_outcome="not_started",
        )
    db_path = target.db_path
    with ExitStack() as stack:
        stack.enter_context(runtime_db_generation_guard(db_path, exclusive=True, create_intent=False))
        with sqlite_probe.sqlite_connections_locked_out(db_path):
            pass
        _probe_wal_shm_unlocked(db_path)

        with closing(
            open_budgeted_sqlite(
                db_path,
                db_path.as_uri() + "?mode=rw",
                uri=True,
                timeout=0.0,
                isolation_level=None,
            )
        ) as conn:
            conn.execute("PRAGMA busy_timeout=0")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            try:
                metadata_present, generation, raw_value = read_runtime_schema_generation(conn)
                has_blobs = has_live_tool_result_blobs(conn)
                if not metadata_present:
                    if has_blobs:
                        raise _AdoptionFailure(
                            "RUNTIME_DB_RECOVERY_REQUIRED",
                            f"owner {target.owner} 存在外置引用表但缺少 metadata 表。",
                            reason="metadata_missing_with_blobs",
                        )
                    conn.rollback()
                    return _owner_record(
                        target,
                        status="verified",
                        reason="no_metadata_no_blobs",
                        effect_outcome="not_started",
                    )
                owner_meta, prior_meta = _read_blob_metadata_headers(conn)
                _validate_blob_metadata_headers(owner_meta, prior_meta)
                adopted = adopt_tool_result_blob_generation_in_tx(conn)
                _, after_generation, _ = read_runtime_schema_generation(conn)
                after_owner, after_prior = _read_blob_metadata_headers(conn)
                conn.commit()
            except BaseException:
                if getattr(conn, "in_transaction", False):
                    conn.rollback()
                raise

            if adopted:
                try:
                    journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                    if journal_mode == "wal":
                        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                except sqlite3.OperationalError:
                    pass
                return _owner_record(
                    target,
                    status="adopted",
                    reason="adopted_tool_result_blob_v1",
                    effect_outcome="committed",
                    prior_generation=after_prior,
                    generation=after_generation,
                    has_live_blobs=has_blobs,
                )

            effective_prior = after_prior if after_prior is not None else ("absent" if raw_value is None else str(generation))
            return _owner_record(
                target,
                status="verified",
                reason="already_generation_2"
                if after_generation >= RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS
                else "inline_or_empty_preserved",
                effect_outcome="not_started",
                prior_generation=effective_prior,
                generation=after_generation,
                has_live_blobs=has_blobs,
            )


def _summarize_counts(records: list[dict[str, Any]]) -> dict[str, int]:
    distinct_owners = {str(row.get("owner_home") or row.get("owner")) for row in records}
    return {
        "total_owners": len(distinct_owners),
        "total_databases": len(records),
        "verified": sum(1 for row in records if row.get("status") == "verified"),
        "adopted": sum(1 for row in records if row.get("status") == "adopted"),
        "missing": sum(1 for row in records if row.get("status") == "missing"),
        "refused": sum(1 for row in records if row.get("status") == "refused"),
        "pending_adoption": sum(1 for row in records if row.get("status") == "pending_adoption"),
    }


def _empty_release_identity() -> dict[str, Any]:
    return {
        "present": False,
        "version": "",
        "release_dir": "",
        "link_target": "",
        "manifest_sha256": "",
        "commit": "",
        "has_gen2_capability": False,
    }


def _release_has_gen2_capability(resolved_dir: Path, manifest: Mapping[str, Any]) -> bool:
    raw_gen = manifest.get("runtime_db_schema_generation")
    if isinstance(raw_gen, (int, float)) and not isinstance(raw_gen, bool) and int(raw_gen) >= 2:
        return True
    protocols = manifest.get("protocols")
    if isinstance(protocols, Mapping):
        proto_gen = protocols.get("runtime_db_generation")
        if isinstance(proto_gen, (int, float)) and not isinstance(proto_gen, bool) and int(proto_gen) >= 2:
            return True
    lib_dir = resolved_dir / "runtime" / "lib"
    if _lstat_optional(lib_dir) is not None:
        for pattern in (
            "python3.*/site-packages/agent_py_agent/agent/runtime_db/offline_generation_adoption.pyc",
            "python3.*/site-packages/agent_py_agent/agent/runtime_db/offline_generation_adoption.py",
        ):
            if any(lib_dir.glob(pattern)):
                return True
    return False


def inspect_release_identity(
    release_path: Path | None,
    *,
    manifest: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """只读核验发行链接或版本目录的不可变身份与代际兼容能力。"""
    if release_path is None:
        return _empty_release_identity()
    st = _lstat_optional(release_path)
    if st is None:
        return _empty_release_identity()
    link_target = ""
    if stat.S_ISLNK(st.st_mode):
        try:
            link_target = os.readlink(release_path)
        except OSError:
            return _empty_release_identity()
    try:
        resolved = release_path.resolve(strict=True)
    except (OSError, RuntimeError):
        return _empty_release_identity()
    manifest_path = resolved / "release.json"
    if _lstat_optional(manifest_path) is None:
        return _empty_release_identity()
    try:
        manifest_bytes = manifest_path.read_bytes()
        parsed = json.loads(manifest_bytes.decode("utf-8"))
    except (OSError, UnicodeError, ValueError):
        return _empty_release_identity()
    if not isinstance(parsed, dict):
        return _empty_release_identity()
    if manifest is not None and isinstance(manifest, Mapping):
        expected_ver = str(manifest.get("version") or "")
        if expected_ver and str(parsed.get("version") or "") != expected_ver:
            return _empty_release_identity()
    version = str(parsed.get("version") or resolved.name)
    if resolved.parent.name == "releases" and resolved.name != version:
        return _empty_release_identity()
    return {
        "present": True,
        "version": version,
        "release_dir": resolved.name,
        "link_target": link_target,
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "commit": str(parsed.get("commit") or parsed.get("base_commit") or ""),
        "has_gen2_capability": _release_has_gen2_capability(resolved, parsed),
    }


def _normalize_release_identity(identity: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(identity, Mapping) or not identity.get("version"):
        return _empty_release_identity()
    return {
        "present": bool(identity.get("present", True)),
        "version": str(identity.get("version") or ""),
        "release_dir": str(identity.get("release_dir") or identity.get("version") or ""),
        "link_target": str(identity.get("link_target") or ""),
        "manifest_sha256": str(identity.get("manifest_sha256") or ""),
        "commit": str(identity.get("commit") or ""),
        "has_gen2_capability": bool(identity.get("has_gen2_capability", False)),
    }


def _same_release(left: Mapping[str, Any] | None, right: Mapping[str, Any] | None) -> bool:
    if not isinstance(left, Mapping) or not isinstance(right, Mapping):
        return False
    left_ver = str(left.get("version") or "")
    right_ver = str(right.get("version") or "")
    if not left_ver or left_ver != right_ver:
        return False
    left_sha = str(left.get("manifest_sha256") or "")
    right_sha = str(right.get("manifest_sha256") or "")
    if left_sha and right_sha and left_sha != right_sha:
        return False
    return True


def _merge_compatible_releases(
    existing: Sequence[Mapping[str, Any]] | None,
    addition: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    items = list(existing or ())
    if addition is not None:
        items.append(addition)
    for item in items:
        norm = _normalize_release_identity(item)
        if not norm["present"] or not norm["version"]:
            continue
        key = (norm["version"], norm["manifest_sha256"])
        if key in seen:
            continue
        seen.add(key)
        merged.append(norm)
    return merged


def _is_release_compatible(
    identity: Mapping[str, Any] | None,
    compatible_releases: Sequence[Mapping[str, Any]],
    *,
    candidate_release: Mapping[str, Any] | None = None,
) -> bool:
    if not isinstance(identity, Mapping) or not identity.get("present") or not identity.get("version"):
        return False
    if identity.get("has_gen2_capability"):
        return True
    if candidate_release is not None and _same_release(identity, candidate_release):
        return True
    return any(_same_release(identity, item) for item in compatible_releases)


def _infer_current_link(state_path: Path | None, current_link_path: Path | None) -> Path | None:
    if current_link_path is not None:
        return current_link_path
    if state_path is None:
        return None
    candidate = state_path.parent / "current"
    try:
        if _lstat_optional(candidate) is not None:
            return candidate
    except OSError:
        return None
    return None


def _load_prior_context(
    state_path: Path | None,
    *,
    current_link_path: Path | None = None,
) -> dict[str, Any]:
    context: dict[str, Any] = {
        "payload": None,
        "corrupt": False,
        "prior_data_partial": False,
        "prior_data_committed": False,
        "prior_activation_pending": False,
        "prior_previous_release": None,
        "prior_candidate_release": None,
        "compatible_releases": [],
        "reconciled_current": None,
    }
    if state_path is None:
        return context
    try:
        if _lstat_optional(state_path) is None:
            return context
        payload = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        context["corrupt"] = True
        context["prior_data_partial"] = True
        context["prior_activation_pending"] = True
        return context
    if not isinstance(payload, dict):
        context["corrupt"] = True
        context["prior_data_partial"] = True
        context["prior_activation_pending"] = True
        return context
    context["payload"] = payload
    if payload.get("schema") != ADOPTION_RECEIPT_SCHEMA:
        return context

    compatible = _merge_compatible_releases(payload.get("compatible_releases"))
    phase = payload.get("phase")
    state = payload.get("state")
    effect = payload.get("effect_outcome")
    data_adoption = payload.get("data_adoption") if isinstance(payload.get("data_adoption"), dict) else {}
    activation = payload.get("activation") if isinstance(payload.get("activation"), dict) else None

    prior_data_partial = (
        phase in {"in_progress", "partial"}
        or state == "partial"
        or effect == "partial"
        or data_adoption.get("state") in {"in_progress", "partial"}
    )
    prior_data_committed = (
        effect == "committed"
        or data_adoption.get("effect_outcome") == "committed"
        or any(row.get("status") == "adopted" for row in payload.get("owners", ()) if isinstance(row, dict))
    )
    context["prior_data_partial"] = prior_data_partial
    context["prior_data_committed"] = prior_data_committed

    inferred_current = _infer_current_link(state_path, current_link_path)
    actual_current = inspect_release_identity(inferred_current) if inferred_current is not None else _empty_release_identity()

    if activation is not None:
        act_state = str(activation.get("state") or "")
        prev_rel = activation.get("previous_release") or payload.get("previous_release")
        cand_rel = activation.get("candidate_release") or payload.get("candidate_release")
        context["prior_previous_release"] = prev_rel if isinstance(prev_rel, Mapping) else None
        context["prior_candidate_release"] = cand_rel if isinstance(cand_rel, Mapping) else None
        if act_state == "completed":
            if activation.get("required"):
                compatible = _merge_compatible_releases(
                    compatible,
                    activation.get("verified_current") or context["prior_candidate_release"],
                )
            context["prior_activation_pending"] = prior_data_partial
        elif act_state == "pending" or prior_data_partial or (prior_data_committed and act_state != "not_required"):
            if (
                not prior_data_partial
                and actual_current["present"]
                and _is_release_compatible(
                    actual_current,
                    compatible,
                    candidate_release=context["prior_candidate_release"],
                )
            ):
                if context["prior_candidate_release"] is not None and _same_release(
                    actual_current, context["prior_candidate_release"]
                ):
                    compatible = _merge_compatible_releases(compatible, actual_current)
                    context["reconciled_current"] = actual_current
                context["prior_activation_pending"] = False
            else:
                context["prior_activation_pending"] = True
        else:
            context["prior_activation_pending"] = prior_data_partial
    else:
        # 历史无 activation 字段回执：保留已切换成功的完成态，仅对未完成或 current 未切换的已提交回执阻断。
        if prior_data_partial or (state != "completed" and prior_data_committed):
            context["prior_activation_pending"] = True
        elif state == "completed" and prior_data_committed:
            hist_ver = str(payload.get("release_version") or "")
            if hist_ver and inferred_current is not None:
                if actual_current["present"] and (
                    actual_current["version"] == hist_ver or _is_release_compatible(actual_current, compatible)
                ):
                    compatible = _merge_compatible_releases(compatible, actual_current)
                    context["prior_activation_pending"] = False
                else:
                    context["prior_activation_pending"] = True
                    context["prior_previous_release"] = actual_current if actual_current["present"] else None
                    context["prior_candidate_release"] = {
                        "present": True,
                        "version": hist_ver,
                        "release_dir": hist_ver,
                        "link_target": "",
                        "manifest_sha256": "",
                        "commit": "",
                        "has_gen2_capability": True,
                    }

    context["compatible_releases"] = compatible
    return context


def _prior_partial_state(state_path: Path | None) -> bool:
    ctx = _load_prior_context(state_path)
    return bool(ctx["corrupt"] or ctx["prior_data_partial"] or ctx["prior_activation_pending"])


def _persist_receipt(state_path: Path | None, receipt: dict[str, Any]) -> None:
    if state_path is None:
        return
    state_path.parent.mkdir(parents=True, exist_ok=True)
    write_private_json_file_atomic(state_path, receipt)


def _build_receipt(
    *,
    phase: str,
    state: str,
    release_version: str,
    home_root: Path,
    effect_outcome: str,
    error_code: str,
    next_action: str,
    owners: list[dict[str, Any]],
    started_at: float,
    completed_at: float | None = None,
    previous_release: Mapping[str, Any] | None = None,
    candidate_release: Mapping[str, Any] | None = None,
    compatible_releases: Sequence[Mapping[str, Any]] = (),
    data_adoption_state: str | None = None,
    activation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    now = time.time()
    counts = _summarize_counts(owners)
    norm_prev = _normalize_release_identity(previous_release)
    norm_cand = _normalize_release_identity(candidate_release)
    if not norm_cand["version"] and release_version:
        norm_cand = {
            **_empty_release_identity(),
            "present": True,
            "version": str(release_version),
            "release_dir": str(release_version),
        }
    resolved_data_state = data_adoption_state or (
        "completed" if state in {"completed", "awaiting_activation"} else state
    )
    act_payload = dict(activation) if isinstance(activation, Mapping) else {
        "state": "not_required",
        "required": False,
        "required_generation": None,
        "previous_release": norm_prev,
        "candidate_release": norm_cand,
        "verified_current": None,
        "recovery_action": "",
        "last_error": "",
        "settled_at": None,
    }
    return {
        "schema": ADOPTION_RECEIPT_SCHEMA,
        "phase": phase,
        "state": state,
        "release_version": str(release_version or ""),
        "home_root": str(home_root),
        "effect_outcome": effect_outcome,
        "error_code": error_code,
        "next_action": next_action,
        "counts": counts,
        "owners": owners,
        "previous_release": norm_prev,
        "candidate_release": norm_cand,
        "compatible_releases": _merge_compatible_releases(compatible_releases),
        "data_adoption": {
            "state": resolved_data_state,
            "effect_outcome": effect_outcome,
            "adopted": counts["adopted"],
            "verified": counts["verified"],
            "missing": counts["missing"],
            "refused": counts["refused"],
            "pending_adoption": counts["pending_adoption"],
        },
        "activation": act_payload,
        "started_at": started_at,
        "updated_at": now,
        "completed_at": completed_at,
    }


def _discover_targets_for_roots(
    roots: Sequence[Path],
    *,
    primary_identity: OwnerIdentity | None = None,
) -> list[RuntimeDbAdoptionTarget]:
    targets: list[RuntimeDbAdoptionTarget] = []
    seen_dbs: set[Path] = set()
    for idx, root in enumerate(roots):
        ident = primary_identity if idx == 0 else None
        for item in discover_runtime_db_targets(root, primary_identity=ident):
            key = item.db_path.resolve(strict=False)
            if key not in seen_dbs:
                seen_dbs.add(key)
                targets.append(item)
    return sorted(targets, key=lambda item: (item.owner, str(item.db_path)))


def _build_activation_payload(
    *,
    state: str,
    required: bool,
    required_generation: int | None,
    previous_release: Mapping[str, Any] | None,
    candidate_release: Mapping[str, Any] | None,
    verified_current: Mapping[str, Any] | None = None,
    recovery_action: str = "",
    last_error: str = "",
    settled_at: float | None = None,
) -> dict[str, Any]:
    return {
        "state": state,
        "required": bool(required),
        "required_generation": required_generation,
        "previous_release": _normalize_release_identity(previous_release),
        "candidate_release": _normalize_release_identity(candidate_release),
        "verified_current": _normalize_release_identity(verified_current) if verified_current is not None else None,
        "recovery_action": recovery_action,
        "last_error": last_error,
        "settled_at": settled_at,
    }


def record_adoption_discovery_error(
    state_path: Path | None,
    *,
    home_root: Path,
    release_version: str = "",
    error: BaseException,
    previous_release: Mapping[str, Any] | None = None,
    candidate_release: Mapping[str, Any] | None = None,
    current_link_path: Path | None = None,
) -> None:
    """将根解析阶段出现的权限/目录异常落盘为结构化回执并保留未决激活义务。"""
    started_at = time.time()
    ctx = _load_prior_context(state_path, current_link_path=current_link_path)
    effective_previous = ctx["prior_previous_release"] or previous_release
    if ctx["prior_data_partial"] or ctx["prior_activation_pending"]:
        half_adopted = True
        data_state = "partial" if ctx["prior_data_partial"] else "completed"
        effect = "partial" if ctx["prior_data_partial"] else "committed"
        activation = _build_activation_payload(
            state="pending",
            required=True,
            required_generation=RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS,
            previous_release=effective_previous,
            candidate_release=candidate_release or ctx["prior_candidate_release"],
            recovery_action="fix_root_permissions_and_retry_or_run_offline_rollback",
            last_error=f"{type(error).__name__}: {error}",
        )
    else:
        half_adopted = False
        data_state = "refused"
        effect = "not_started"
        activation = _build_activation_payload(
            state="not_required",
            required=False,
            required_generation=None,
            previous_release=effective_previous,
            candidate_release=candidate_release,
            recovery_action="fix_root_permissions_and_retry",
            last_error=f"{type(error).__name__}: {error}",
        )
    next_action = f"无法安全读取安装数据配置或根目录（{type(error).__name__}: {error}），已阻止切换。"
    receipt = _build_receipt(
        phase="partial" if half_adopted else "refused",
        state="partial" if half_adopted else "refused",
        release_version=release_version,
        home_root=home_root,
        effect_outcome=effect,
        error_code="OWNER_SCOPE_UNAVAILABLE",
        next_action=next_action,
        owners=[],
        started_at=started_at,
        previous_release=effective_previous,
        candidate_release=candidate_release,
        compatible_releases=ctx["compatible_releases"],
        data_adoption_state=data_state,
        activation=activation,
    )
    _persist_receipt(state_path, receipt)
    raise RuntimeGenerationAdoptionError(next_action, receipt=receipt, half_adopted=half_adopted) from error


def adopt_offline_runtime_db_generations(
    home_root: Path | Sequence[Path],
    *,
    primary_identity: OwnerIdentity | None = None,
    state_path: Path | None = None,
    release_version: str = "",
    raise_on_failure: bool = True,
    on_before_adopt: Callable[[RuntimeDbAdoptionTarget], None] | None = None,
    previous_release: Mapping[str, Any] | None = None,
    candidate_release: Mapping[str, Any] | None = None,
    current_link_path: Path | None = None,
) -> dict[str, Any]:
    """停写升级切换前核对并接管全部既有 owner 的 runtime.db 外置结果代际。"""
    roots = [Path(home_root)] if isinstance(home_root, (str, Path)) else [Path(item) for item in home_root]
    primary_root = roots[0] if roots else Path()
    started_at = time.time()
    ctx = _load_prior_context(state_path, current_link_path=current_link_path)
    prior_partial = bool(ctx["prior_data_partial"])
    prior_committed = bool(ctx["prior_data_committed"])
    prior_activation_pending = bool(ctx["prior_activation_pending"])
    compatible_releases = list(ctx["compatible_releases"])

    if previous_release is None and current_link_path is not None:
        previous_release = inspect_release_identity(current_link_path)
    effective_previous = (
        ctx["prior_previous_release"]
        if (prior_activation_pending and ctx["prior_previous_release"] is not None)
        else previous_release
    )
    effective_candidate = candidate_release if candidate_release is not None else (
        {
            **_empty_release_identity(),
            "present": bool(release_version),
            "version": str(release_version or ""),
            "release_dir": str(release_version or ""),
        }
        if release_version
        else _empty_release_identity()
    )
    installer_managed = candidate_release is not None or current_link_path is not None

    # 阶段 0：完整枚举全部基础与各类 owner 运行库。
    try:
        targets = _discover_targets_for_roots(roots, primary_identity=primary_identity)
    except Exception as exc:
        failure = exc if isinstance(exc, _AdoptionFailure) else _AdoptionFailure(
            "OWNER_SCOPE_UNAVAILABLE",
            f"owner 枚举失败（{type(exc).__name__}），已阻止升级。",
            reason="enumeration_error",
        )
        half_adopted = prior_partial or prior_activation_pending
        if prior_partial:
            effect = "partial"
            data_state = "partial"
        elif prior_activation_pending or prior_committed:
            effect = "committed" if prior_committed else "partial"
            data_state = "completed" if prior_committed and not prior_partial else "partial"
        else:
            effect = "not_started"
            data_state = "refused"
        activation = _build_activation_payload(
            state="pending" if half_adopted else "not_required",
            required=half_adopted,
            required_generation=RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS if half_adopted else None,
            previous_release=effective_previous,
            candidate_release=effective_candidate,
            recovery_action="retry_install_after_fixing_discovery_or_run_offline_rollback" if half_adopted else "",
            last_error=f"{failure.error_code}: {failure.next_action}",
        )
        receipt = _build_receipt(
            phase="partial" if half_adopted else "refused",
            state="partial" if half_adopted else "refused",
            release_version=release_version,
            home_root=primary_root,
            effect_outcome=effect,
            error_code=failure.error_code,
            next_action=failure.next_action,
            owners=[],
            started_at=started_at,
            previous_release=effective_previous,
            candidate_release=effective_candidate,
            compatible_releases=compatible_releases,
            data_adoption_state=data_state,
            activation=activation,
        )
        _persist_receipt(state_path, receipt)
        if raise_on_failure:
            raise RuntimeGenerationAdoptionError(failure.next_action, receipt=receipt, half_adopted=half_adopted) from exc
        return receipt

    # 阶段 1：全量只读预检（先不写任何库，避免已知阻断下把其它 owner 提前升代）。
    records: list[dict[str, Any]] = []
    pending_indices: list[int] = []
    for idx, target in enumerate(targets):
        record, needs_adoption = _inspect_target(target)
        records.append(record)
        if needs_adoption:
            pending_indices.append(idx)

    refused_rows = [row for row in records if row.get("status") == "refused"]
    if refused_rows:
        first = refused_rows[0]
        half_adopted = prior_partial or prior_activation_pending
        if prior_partial:
            effect = "partial"
            data_state = "partial"
        elif prior_activation_pending or prior_committed:
            effect = "committed" if prior_committed else "partial"
            data_state = "completed" if prior_committed and not prior_partial else "partial"
        else:
            effect = "not_started"
            data_state = "refused"
        activation = _build_activation_payload(
            state="pending" if half_adopted else "not_required",
            required=half_adopted,
            required_generation=RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS if half_adopted else None,
            previous_release=effective_previous,
            candidate_release=effective_candidate,
            recovery_action="retry_install_or_run_offline_rollback" if half_adopted else "",
            last_error=f"{first.get('error_code')}: {first.get('next_action')}",
        )
        receipt = _build_receipt(
            phase="partial" if half_adopted else "refused",
            state="partial" if half_adopted else "refused",
            release_version=release_version,
            home_root=primary_root,
            effect_outcome=effect,
            error_code=str(first.get("error_code") or "STORE_UNAVAILABLE"),
            next_action=str(first.get("next_action") or ""),
            owners=records,
            started_at=started_at,
            previous_release=effective_previous,
            candidate_release=effective_candidate,
            compatible_releases=compatible_releases,
            data_adoption_state=data_state,
            activation=activation,
        )
        _persist_receipt(state_path, receipt)
        if raise_on_failure:
            raise RuntimeGenerationAdoptionError(
                f"runtime.db 代际升级核对未通过（{first['owner']}: {first['error_code']}）：{first['next_action']}",
                receipt=receipt,
                half_adopted=half_adopted,
            )
        return receipt

    if not pending_indices:
        # 零新升代分支：严禁覆盖先前尚未激活的已提交升代义务。
        if prior_activation_pending or prior_partial:
            effect = "committed"
            if installer_managed:
                activation = _build_activation_payload(
                    state="pending",
                    required=True,
                    required_generation=RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS,
                    previous_release=effective_previous,
                    candidate_release=effective_candidate,
                    recovery_action="publish_compatible_current_or_run_offline_rollback",
                )
                receipt = _build_receipt(
                    phase="awaiting_activation",
                    state="awaiting_activation",
                    release_version=release_version,
                    home_root=primary_root,
                    effect_outcome=effect,
                    error_code="",
                    next_action="运行库代际接管已提交，等待发布并验证兼容新版本后激活。",
                    owners=records,
                    started_at=started_at,
                    previous_release=effective_previous,
                    candidate_release=effective_candidate,
                    compatible_releases=compatible_releases,
                    data_adoption_state="completed",
                    activation=activation,
                )
                _persist_receipt(state_path, receipt)
                return receipt
            receipt = _build_receipt(
                phase="completed",
                state="completed",
                release_version=release_version,
                home_root=primary_root,
                effect_outcome=effect,
                error_code="",
                next_action="",
                owners=records,
                started_at=started_at,
                completed_at=time.time(),
                previous_release=effective_previous,
                candidate_release=effective_candidate,
                compatible_releases=compatible_releases,
                data_adoption_state="completed",
                activation=_build_activation_payload(
                    state="completed",
                    required=True,
                    required_generation=RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS,
                    previous_release=effective_previous,
                    candidate_release=effective_candidate,
                    settled_at=time.time(),
                ),
            )
            _persist_receipt(state_path, receipt)
            return receipt

        if ctx["reconciled_current"] is not None:
            compatible_releases = _merge_compatible_releases(compatible_releases, ctx["reconciled_current"])
        prev_compatible = _is_release_compatible(effective_previous, compatible_releases)
        receipt = _build_receipt(
            phase="completed",
            state="completed",
            release_version=release_version,
            home_root=primary_root,
            effect_outcome="not_started",
            error_code="",
            next_action="",
            owners=records,
            started_at=started_at,
            completed_at=time.time(),
            previous_release=effective_previous,
            candidate_release=effective_candidate,
            compatible_releases=compatible_releases,
            data_adoption_state="completed",
            activation=_build_activation_payload(
                state="not_required",
                required=False,
                required_generation=None,
                previous_release=effective_previous,
                candidate_release=effective_candidate,
                verified_current=ctx["reconciled_current"],
                recovery_action="",
                settled_at=time.time() if prev_compatible else None,
            ),
        )
        _persist_receipt(state_path, receipt)
        return receipt

    # 阶段 2：先落盘旧版本/候选身份与待激活义务，再逐 owner 原子写入代际 2。
    adopted_this_run = False
    pre_mutation_activation = _build_activation_payload(
        state="pending",
        required=True,
        required_generation=RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS,
        previous_release=effective_previous,
        candidate_release=effective_candidate,
        recovery_action="complete_adoption_and_publish_compatible_current",
    )
    in_progress_receipt = _build_receipt(
        phase="in_progress",
        state="partial",
        release_version=release_version,
        home_root=primary_root,
        effect_outcome="partial" if (prior_partial or prior_committed or prior_activation_pending) else "not_started",
        error_code="",
        next_action="正在逐 owner 执行 runtime.db 代际接管。",
        owners=records,
        started_at=started_at,
        previous_release=effective_previous,
        candidate_release=effective_candidate,
        compatible_releases=compatible_releases,
        data_adoption_state="in_progress",
        activation=pre_mutation_activation,
    )
    _persist_receipt(state_path, in_progress_receipt)

    for idx in pending_indices:
        target = targets[idx]
        try:
            if on_before_adopt is not None:
                on_before_adopt(target)
            updated = _adopt_target(target)
            records[idx] = updated
            if updated.get("status") == "adopted":
                adopted_this_run = True
            has_committed_data = adopted_this_run or prior_partial or prior_committed or prior_activation_pending
            progress = _build_receipt(
                phase="in_progress",
                state="partial",
                release_version=release_version,
                home_root=primary_root,
                effect_outcome="partial" if has_committed_data else "not_started",
                error_code="",
                next_action="正在逐 owner 执行 runtime.db 代际接管。",
                owners=records,
                started_at=started_at,
                previous_release=effective_previous,
                candidate_release=effective_candidate,
                compatible_releases=compatible_releases,
                data_adoption_state="in_progress",
                activation=pre_mutation_activation,
            )
            _persist_receipt(state_path, progress)
        except BaseException as exc:
            is_normal_exc = isinstance(exc, Exception)
            failure = _map_sqlite_or_os_error(exc, target) if is_normal_exc else _AdoptionFailure(
                "INTERNAL_ERROR",
                f"owner {target.owner} 代际接管被中断（{type(exc).__name__}）。",
                reason="interrupted",
            )
            records[idx] = _owner_record(
                target,
                status="refused",
                reason=failure.reason,
                effect_outcome="not_started",
                prior_generation=records[idx].get("prior_generation"),
                generation=records[idx].get("generation"),
                has_live_blobs=bool(records[idx].get("has_live_blobs")),
                error_code=failure.error_code,
                next_action=failure.next_action,
            )
            half_adopted = adopted_this_run or prior_partial or prior_committed or prior_activation_pending
            failed_activation = _build_activation_payload(
                state="pending" if half_adopted else "not_required",
                required=half_adopted,
                required_generation=RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS if half_adopted else None,
                previous_release=effective_previous,
                candidate_release=effective_candidate,
                recovery_action="retry_install_or_run_offline_rollback" if half_adopted else "",
                last_error=f"{failure.error_code}: {failure.next_action}",
            )
            failed_receipt = _build_receipt(
                phase="partial" if half_adopted else "refused",
                state="partial" if half_adopted else "refused",
                release_version=release_version,
                home_root=primary_root,
                effect_outcome="partial" if half_adopted else "not_started",
                error_code=failure.error_code,
                next_action=failure.next_action,
                owners=records,
                started_at=started_at,
                previous_release=effective_previous,
                candidate_release=effective_candidate,
                compatible_releases=compatible_releases,
                data_adoption_state="partial" if half_adopted else "refused",
                activation=failed_activation,
            )
            _persist_receipt(state_path, failed_receipt)
            if not is_normal_exc:
                raise
            if raise_on_failure:
                raise RuntimeGenerationAdoptionError(
                    f"runtime.db 代际接管未完成（{target.owner}: {failure.error_code}）：{failure.next_action}",
                    receipt=failed_receipt,
                    half_adopted=half_adopted,
                ) from exc
            return failed_receipt

    final_effect = "committed" if (adopted_this_run or prior_partial or prior_committed or prior_activation_pending) else "not_started"
    needs_activation = installer_managed and final_effect == "committed"
    if needs_activation:
        pending_activation = _build_activation_payload(
            state="pending",
            required=True,
            required_generation=RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS,
            previous_release=effective_previous,
            candidate_release=effective_candidate,
            recovery_action="publish_compatible_current_or_run_offline_rollback",
        )
        awaiting_receipt = _build_receipt(
            phase="awaiting_activation",
            state="awaiting_activation",
            release_version=release_version,
            home_root=primary_root,
            effect_outcome=final_effect,
            error_code="",
            next_action="运行库代际接管已提交，等待原子切换并验证 current 指向兼容新版本后激活。",
            owners=records,
            started_at=started_at,
            previous_release=effective_previous,
            candidate_release=effective_candidate,
            compatible_releases=compatible_releases,
            data_adoption_state="completed",
            activation=pending_activation,
        )
        _persist_receipt(state_path, awaiting_receipt)
        return awaiting_receipt

    settled_activation = _build_activation_payload(
        state="completed" if final_effect == "committed" else "not_required",
        required=final_effect == "committed",
        required_generation=RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS if final_effect == "committed" else None,
        previous_release=effective_previous,
        candidate_release=effective_candidate,
        recovery_action="",
        settled_at=time.time(),
    )
    completed_receipt = _build_receipt(
        phase="completed",
        state="completed",
        release_version=release_version,
        home_root=primary_root,
        effect_outcome=final_effect,
        error_code="",
        next_action="",
        owners=records,
        started_at=started_at,
        completed_at=time.time(),
        previous_release=effective_previous,
        candidate_release=effective_candidate,
        compatible_releases=compatible_releases,
        data_adoption_state="completed",
        activation=settled_activation,
    )
    _persist_receipt(state_path, completed_receipt)
    return completed_receipt


def verify_and_settle_release_activation(
    state_path: Path,
    *,
    current_link_path: Path,
    candidate_release: Mapping[str, Any] | None = None,
    release_version: str = "",
) -> dict[str, Any]:
    """在 current 原子发布后核验目标发行身份与兼容能力，并幂等结清激活义务。"""
    payload = load_adoption_receipt(state_path)
    if payload is None or payload.get("schema") != ADOPTION_RECEIPT_SCHEMA:
        raise ValueError("缺少有效的运行库代际接管回执，无法结清激活状态。")
    actual_current = inspect_release_identity(current_link_path)
    expected_cand = candidate_release or (payload.get("activation") or {}).get("candidate_release") or payload.get("candidate_release")
    expected_version = str(release_version or (expected_cand or {}).get("version") or payload.get("release_version") or "")
    if not actual_current["present"]:
        raise RuntimeGenerationAdoptionError(
            f"发布激活核验失败：{current_link_path} 不可读或未指向有效发行目录。",
            receipt={**payload, "error_code": "PACKAGE_INSTALL_FAILED"},
            half_adopted=adoption_state_blocks_old_resume(state_path, current_link_path=current_link_path),
        )
    if expected_version and actual_current["version"] != expected_version:
        raise RuntimeGenerationAdoptionError(
            f"发布激活核验失败：current 指向 {actual_current['version']}，预期 {expected_version}。",
            receipt={**payload, "error_code": "PACKAGE_INSTALL_FAILED"},
            half_adopted=adoption_state_blocks_old_resume(state_path, current_link_path=current_link_path),
        )
    if expected_cand is not None and not _same_release(actual_current, expected_cand):
        raise RuntimeGenerationAdoptionError(
            "发布激活核验失败：current 清单摘要与已接管候选版本不一致。",
            receipt={**payload, "error_code": "PACKAGE_INSTALL_FAILED"},
            half_adopted=adoption_state_blocks_old_resume(state_path, current_link_path=current_link_path),
        )

    prior_activation = payload.get("activation") if isinstance(payload.get("activation"), dict) else {}
    prior_data = payload.get("data_adoption") if isinstance(payload.get("data_adoption"), dict) else {}
    required = bool(prior_activation.get("required")) or payload.get("effect_outcome") == "committed"
    compatible = _merge_compatible_releases(
        payload.get("compatible_releases"),
        actual_current if (required or actual_current["has_gen2_capability"]) else None,
    )
    now = time.time()
    settled_activation = _build_activation_payload(
        state="completed" if required else "not_required",
        required=required,
        required_generation=RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS if required else None,
        previous_release=prior_activation.get("previous_release") or payload.get("previous_release"),
        candidate_release=expected_cand or actual_current,
        verified_current=actual_current,
        recovery_action="",
        last_error="",
        settled_at=now,
    )
    updated = {
        **payload,
        "phase": "completed",
        "state": "completed",
        "release_version": actual_current["version"] or str(payload.get("release_version") or ""),
        "error_code": "",
        "next_action": "",
        "candidate_release": _normalize_release_identity(expected_cand or actual_current),
        "compatible_releases": compatible,
        "data_adoption": {
            **(prior_data or {}),
            "state": "completed",
            "effect_outcome": str(payload.get("effect_outcome") or "not_started"),
        },
        "activation": settled_activation,
        "updated_at": now,
        "completed_at": payload.get("completed_at") or now,
    }
    _persist_receipt(state_path, updated)
    return updated


def reconcile_activation_state(
    state_path: Path | None,
    current_link_path: Path | None,
) -> dict[str, Any] | None:
    """若 current 已发布兼容候选但最终回执结清被中断，则核验实际 current 并幂等完成。"""
    if state_path is None or current_link_path is None:
        return None
    ctx = _load_prior_context(state_path, current_link_path=current_link_path)
    if ctx["payload"] is None:
        return None
    if ctx["reconciled_current"] is not None:
        return verify_and_settle_release_activation(
            state_path,
            current_link_path=current_link_path,
            candidate_release=ctx["reconciled_current"],
            release_version=str(ctx["reconciled_current"].get("version") or ""),
        )
    return ctx["payload"]


def record_activation_publication_failure(
    state_path: Path | None,
    *,
    error: BaseException,
    current_link_path: Path | None = None,
) -> dict[str, Any] | None:
    """在数据已升代但启动器/current 发布失败时，保留停服维护与结构化恢复动作。"""
    if state_path is None:
        return None
    ctx = _load_prior_context(state_path, current_link_path=current_link_path)
    payload = ctx["payload"]
    if payload is None or not (ctx["prior_activation_pending"] or ctx["prior_data_partial"]):
        return payload
    prior_activation = payload.get("activation") if isinstance(payload.get("activation"), dict) else {}
    code = str(getattr(error, "error_code", "") or "PACKAGE_INSTALL_FAILED")
    next_action = (
        f"新版本发布尚未完成（{type(error).__name__}: {error}），运行库已处于新代际；"
        "已保留停服维护状态并阻止不兼容旧版本恢复。请修复发布路径权限或存储故障后重试更新，"
        "或按 docs/guides/PRIVATE_OFFLINE_RELEASE.md 使用随包 prepare_runtime_db_rollback 完成离线回退转换。"
    )
    updated_activation = {
        **prior_activation,
        "state": "pending",
        "required": True,
        "required_generation": prior_activation.get("required_generation") or RUNTIME_DB_SCHEMA_GENERATION_TOOL_RESULT_BLOBS,
        "recovery_action": "fix_publication_blocker_and_retry_or_run_offline_rollback",
        "last_error": f"{type(error).__name__}: {error}",
    }
    updated = {
        **payload,
        "phase": "partial" if ctx["prior_data_partial"] else "awaiting_activation",
        "state": "partial" if ctx["prior_data_partial"] else "awaiting_activation",
        "error_code": code,
        "next_action": next_action,
        "activation": updated_activation,
        "updated_at": time.time(),
    }
    _persist_receipt(state_path, updated)
    return updated


def adoption_state_blocks_old_resume(
    state_path: Path | None,
    error: BaseException | None = None,
    *,
    current_link_path: Path | None = None,
) -> bool:
    """判断失败是否已形成半采用或已提交升代但当前 current 不兼容状态；此时严禁重启旧服务。"""
    if isinstance(error, RuntimeGenerationAdoptionError) and error.half_adopted:
        return True
    inferred_current = _infer_current_link(state_path, current_link_path)
    ctx = _load_prior_context(state_path, current_link_path=inferred_current)
    if ctx["corrupt"] or ctx["prior_data_partial"]:
        return True
    if ctx["reconciled_current"] is not None and state_path is not None and inferred_current is not None:
        try:
            verify_and_settle_release_activation(
                state_path,
                current_link_path=inferred_current,
                candidate_release=ctx["reconciled_current"],
                release_version=str(ctx["reconciled_current"].get("version") or ""),
            )
        except (OSError, ValueError):
            pass
        return False
    if ctx["prior_activation_pending"]:
        return True
    if ctx["prior_data_committed"] and inferred_current is not None:
        actual_current = inspect_release_identity(inferred_current)
        if actual_current["present"] and _is_release_compatible(
            actual_current,
            ctx["compatible_releases"],
            candidate_release=ctx["prior_candidate_release"],
        ):
            return False
        payload = ctx["payload"]
        if isinstance(payload, dict) and isinstance(payload.get("activation"), dict):
            if payload["activation"].get("state") == "completed":
                return True
    return False


def merge_adoption_receipts(
    receipts: list[dict[str, Any]],
    *,
    release_version: str = "",
) -> dict[str, Any]:
    """合并同一安装下多个 home root（如自定义 my_agent_home 与 prefix/data）的核对回执。"""
    if len(receipts) == 1:
        return receipts[0]
    all_owners: list[dict[str, Any]] = []
    for item in receipts:
        all_owners.extend(item.get("owners") or ())
    any_partial = any(item.get("state") == "partial" or item.get("effect_outcome") == "partial" for item in receipts)
    any_committed = any(item.get("effect_outcome") == "committed" for item in receipts)
    any_refused = any(item.get("state") in {"refused", "partial"} for item in receipts)
    effect = "partial" if any_partial else ("committed" if any_committed else "not_started")
    state = "partial" if any_partial else ("refused" if any_refused else "completed")
    first_err = next((item for item in receipts if item.get("error_code")), {})
    return {
        "schema": ADOPTION_RECEIPT_SCHEMA,
        "phase": state,
        "state": state,
        "release_version": str(release_version or ""),
        "home_root": ",".join(str(item.get("home_root") or "") for item in receipts),
        "effect_outcome": effect,
        "error_code": str(first_err.get("error_code") or ""),
        "next_action": str(first_err.get("next_action") or ""),
        "counts": _summarize_counts(all_owners),
        "owners": all_owners,
        "roots": receipts,
    }


def load_adoption_receipt(state_path: Path) -> dict[str, Any] | None:
    """读取最近一次安装代际核对回执；不存在时返回 None。"""
    if _lstat_optional(state_path) is None:
        return None
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    return payload if isinstance(payload, dict) else None


def is_error_code_registered(code: str) -> bool:
    """供测试/诊断核对错误码登记状态，不吞未登记错误码。"""
    from ..contracts.error_taxonomy import ERROR_CONTRACTS

    return code in ERROR_CONTRACTS


def format_adoption_summary(receipt: Mapping[str, Any]) -> str:
    counts = receipt.get("counts") or {}
    return (
        f"state={receipt.get('state')} effect={receipt.get('effect_outcome')} "
        f"owners={counts.get('total_owners', 0)} dbs={counts.get('total_databases', 0)} "
        f"adopted={counts.get('adopted', 0)} verified={counts.get('verified', 0)} "
        f"missing={counts.get('missing', 0)} refused={counts.get('refused', 0)}"
    )


__all__ = [
    "ADOPTION_RECEIPT_FILENAME",
    "ADOPTION_RECEIPT_SCHEMA",
    "RuntimeDbAdoptionTarget",
    "RuntimeGenerationAdoptionError",
    "adopt_offline_runtime_db_generations",
    "adoption_state_blocks_old_resume",
    "discover_runtime_db_targets",
    "format_adoption_summary",
    "inspect_release_identity",
    "load_adoption_receipt",
    "merge_adoption_receipts",
    "reconcile_activation_state",
    "record_activation_publication_failure",
    "record_adoption_discovery_error",
    "verify_and_settle_release_activation",
]
