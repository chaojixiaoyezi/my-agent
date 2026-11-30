"""从既有账号和飞书索引解析管理员指定的受管用户。"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterable
from functools import cached_property
from pathlib import Path

from ..common.json_io import jsonl_lines
from ..common.nofollow_fs import open_directory_beneath, read_bytes_beneath
from ..common.path_segments import safe_path_segment
from ..plugin_host.errors import HostAPIError
from ..plugin_host.owner_context import reject_constant, unique_object, validate_local_user_id
from ..session_lock.store import (
    MAX_LOGIN_USERNAME_LOOKUP,
    CredentialUpdateError,
    SessionLockStore,
    normalize_login_username,
)
from .home_layout import home_paths
from .identity_store import ProviderIdentityRecord, lookup_provider_identity
from .local_user_store import LocalUserStore
from .owner_resolver import owner_identity_from_owner_id

_FEISHU_PREFIX = "providers/feishu/users/"
_FEISHU_INDEX_PARTS = ("identity", "provider_identity", "feishu.jsonl")
# 与飞书登录使用的原身份索引读预算一致。
_FEISHU_INDEX_MAX_BYTES = 2 * 1024 * 1024
# 全局显示名解析必须核完账号登记目录。超过预算时用明确的 owner_id 继续操作。
_LOCAL_LOOKUP_MAX_ENTRIES = 10_000
_EXPLICIT_TARGET = "请使用规范 owner_id（如 providers/feishu/users/ou_example 或 local/alice）指定目标。"


class ManagedOwnerIdentityError(HostAPIError):
    """携带可公开的定位信息，调用方仍负责授权及写入校验。"""

    def __init__(self, code, status, message, next_action, *, details: dict[str, object] | None = None):
        super().__init__(code, status, message=message)
        self.details = {**(details or {}), "effect_outcome": self.outcome, "next_action": next_action}
        self.next_action = next_action

    def to_payload(self):
        return {**super().to_payload(), "details": self.details}


def _unavailable(source: str, cause: str) -> ManagedOwnerIdentityError:
    return ManagedOwnerIdentityError(
        "OWNER_IDENTITY_STORE_UNAVAILABLE", 503, "身份来源暂时无法完整读取，未开始目标操作。",
        f"请核对 {source} 状态，或使用已知的规范 owner_id 指定目标。",
        details={"source": source, "cause": cause},
    )


def _canonical_owner_id(target: str) -> str:
    if target.startswith("local/users/"):
        target = "local/" + target.removeprefix("local/users/")
    try:
        owner = owner_identity_from_owner_id(target)
        if (owner.provider != "local" or owner.owner_kind == "group") and target.startswith("providers/"):
            bucket = "groups" if owner.owner_kind == "group" else "users"
            canonical = f"providers/{owner.provider}/{bucket}/{owner.owner_id}"
        elif target.startswith("local/"):
            canonical = "local/" + owner.owner_id
        else:
            canonical = ""
        if canonical == target:
            return canonical
    except ValueError:
        pass
    raise ManagedOwnerIdentityError(
        "INVALID_OWNER_IDENTITY", 422, "目标的规范 owner_id 格式无效。", _EXPLICIT_TARGET,
    )


class ManagedOwnerIdentitySnapshot:
    """每次管理请求内共享的惰性只读投影，列表只读取当前页的本地账号。"""

    def __init__(self, root: str | Path):
        self.root = Path(root).expanduser().resolve()
        self._usernames: dict[str, str | None | ManagedOwnerIdentityError] = {}

    def prefetch(self, owner_ids: Iterable[str]) -> None:
        """按页批量查询已发现的飞书主体，该页后续行复用同一回执。"""
        subjects = sorted({
            owner_id.removeprefix(_FEISHU_PREFIX) for owner_id in owner_ids if owner_id.startswith(_FEISHU_PREFIX)
        } - self._usernames.keys())
        for start in range(0, len(subjects), MAX_LOGIN_USERNAME_LOOKUP):
            batch = subjects[start:start + MAX_LOGIN_USERNAME_LOOKUP]
            try:
                store = self._lock_store
                names = store.login_usernames(batch) if store is not None else dict.fromkeys(batch)
            except ManagedOwnerIdentityError as exc:
                names = dict.fromkeys(batch, exc)
            except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
                names = dict.fromkeys(batch, _unavailable("session_lock", type(exc).__name__))
            self._usernames.update(names)

    @cached_property
    def _local(self) -> LocalUserStore:
        return LocalUserStore(self.root)

    @property
    def _lock_store(self) -> SessionLockStore | None:
        result = self._lock_store_result
        if isinstance(result, ManagedOwnerIdentityError):
            raise result
        return result

    @cached_property
    def _lock_store_result(self) -> SessionLockStore | ManagedOwnerIdentityError | None:
        try:
            return SessionLockStore.open_existing(self.root)
        except FileNotFoundError:
            return None
        except OSError as exc:
            return _unavailable("session_lock", type(exc).__name__)

    @property
    def _feishu_records(self) -> dict[str, ProviderIdentityRecord]:
        result = self._feishu_records_result
        if isinstance(result, ManagedOwnerIdentityError):
            raise result
        return result

    @cached_property
    def _feishu_records_result(self) -> dict[str, ProviderIdentityRecord] | ManagedOwnerIdentityError:
        # 使用相同 v1 记录与最新行语义。全局唯一性判定需要完整且未损坏的快照。
        try:
            try:
                descriptor = open_directory_beneath(self.root, _FEISHU_INDEX_PARTS[:-1], require_dir_fd=True)
            except FileNotFoundError:
                return {}
            os.close(descriptor)
            data = read_bytes_beneath(
                self.root, _FEISHU_INDEX_PARTS, max_bytes=_FEISHU_INDEX_MAX_BYTES,
                require_dir_fd=True, snapshot_retries=2,
            )
            rows = {}
            for line in jsonl_lines(data.decode("utf-8") if data is not None else ""):
                if not line.strip():
                    continue
                row = json.loads(line, object_pairs_hook=unique_object, parse_constant=reject_constant)
                if type(row) is not dict or type(row.get("display_name", "")) is not str:
                    raise ValueError("invalid identity record")
                record = ProviderIdentityRecord.from_dict(row)
                subject = record.provider_subject_id
                if (type(row.get("provider")) is not str or not record.provider
                        or safe_path_segment(record.provider) != record.provider
                        or record.owner_kind not in {"user", "group", "main"}
                        or not subject or safe_path_segment(subject) != subject
                        or type(row.get("provider_subject_id")) is not str or not record.owner_id
                        or type(row.get("owner_id")) is not str
                        or safe_path_segment(record.owner_id) != record.owner_id):
                    raise ValueError("invalid identity binding")
                rows[subject] = record
            return {subject: row for subject, row in rows.items()
                    if row.provider == "feishu" and row.owner_kind == "user" and row.owner_id == subject}
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            return _unavailable("provider_identity/feishu", type(exc).__name__)

    def _local_user(self, uid):
        try:
            validate_local_user_id(uid)
        except HostAPIError:
            return None
        try:
            return self._local.get(uid)
        except HostAPIError as exc:
            raise _unavailable("local_users", exc.code) from None

    def _feishu_login_owner(self, target: str) -> str | None:
        try:
            target = normalize_login_username(target)
        except CredentialUpdateError:
            return None
        store = self._lock_store
        try:
            uid = store.user_id_for_login_username(target) if store is not None else None
            if uid is None:
                return None
            if type(uid) is not str or not uid or safe_path_segment(uid) != uid:
                raise ValueError("invalid Feishu lock subject")
            return _FEISHU_PREFIX + uid
        except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
            raise _unavailable("session_lock", type(exc).__name__) from None

    def _feishu_username(self, uid: str) -> str | None:
        store = self._lock_store
        try:
            username = self._usernames.get(uid) if uid in self._usernames else (
                store.login_username(uid) if store is not None else None
            )
            if isinstance(username, ManagedOwnerIdentityError):
                raise username
            if username is not None and type(username) is not str:
                raise ValueError("invalid Feishu username")
            return username
        except ManagedOwnerIdentityError:
            raise
        except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
            raise _unavailable("session_lock", type(exc).__name__) from None

    def _local_display_matches(self, display_name: str) -> set[str]:
        # 不跳过有效账号名下的坏文件或消失的账号，否则无法证明名字唯一。
        try:
            descriptor = open_directory_beneath(self.root, ("local_users",), require_dir_fd=True)
        except FileNotFoundError:
            return set()
        except OSError as exc:
            raise _unavailable("local_users", type(exc).__name__) from None
        try:
            before = os.fstat(descriptor)
            with os.scandir(descriptor) as entries:
                result = set()
                for count, entry in enumerate(entries, start=1):
                    if count > _LOCAL_LOOKUP_MAX_ENTRIES:
                        raise _unavailable("local_users", "lookup_budget_exceeded")
                    if not entry.name.endswith(".json"):
                        continue
                    try:
                        uid = validate_local_user_id(entry.name[:-5])
                    except HostAPIError:
                        continue
                    user = self._local_user(uid)
                    if user is None:
                        raise _unavailable("local_users", "record_disappeared")
                    if user.display_name == display_name:
                        result.add("local/" + uid)
            after = os.fstat(descriptor)
            if ((before.st_mtime_ns, before.st_ctime_ns) != (after.st_mtime_ns, after.st_ctime_ns)
                    or self._local.directory_identity(("local_users",)) != [before.st_dev, before.st_ino]):
                raise _unavailable("local_users", "registry_changed")
            return result
        except OSError as exc:
            raise _unavailable("local_users", type(exc).__name__) from None
        finally:
            os.close(descriptor)

    def _view(self, owner_id: str) -> dict:
        errors = []
        if owner_id.startswith(_FEISHU_PREFIX):
            open_id = owner_id.removeprefix(_FEISHU_PREFIX)
            record = _projection_value(self._feishu_record, open_id, errors)
            username = _projection_value(self._feishu_username, open_id, errors)
            view = {"open_id": open_id, "login_username": username,
                    "display_name": (record.display_name or None) if record else None}
        elif owner_id.startswith("local/") and owner_id != "local/main":
            uid = owner_id.removeprefix("local/")
            user = _projection_value(self._local_user, uid, errors)
            view = {"user_id": uid, "display_name": user.display_name if user else None}
        else:
            return {}
        if errors:
            view["identity_load_errors"] = errors
        return view

    def _feishu_record(self, open_id):
        return lookup_provider_identity(
            self._provider_home, provider="feishu", provider_subject_id=open_id, snapshot=self._feishu_records,
        )

    @cached_property
    def _provider_home(self):
        return home_paths(self.root)


def _projection_value(read, subject, errors):
    try:
        return read(subject)
    except ManagedOwnerIdentityError as exc:
        errors.append({"code": exc.code, "source": exc.details["source"], "cause": exc.details["cause"]})
        return None


def managed_owner_identity_view(root: str | Path, owner_id: str, *, snapshot: ManagedOwnerIdentitySnapshot | None = None) -> dict:
    """返回公开身份字段，调用方保留原视图中的 owner_id。"""
    catalog = snapshot if snapshot is not None else ManagedOwnerIdentitySnapshot(root)
    return catalog._view(_canonical_owner_id(owner_id))


def _direct_feishu_directory(root: Path, uid: str) -> tuple[int, int] | None:
    try:
        descriptor = open_directory_beneath(root, ("owners", "providers", "feishu", "users", uid), require_dir_fd=True)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _unavailable("owners/providers/feishu/users", type(exc).__name__) from None
    try:
        info = os.fstat(descriptor)
        return info.st_dev, info.st_ino
    finally:
        os.close(descriptor)


def _single_target(catalog: ManagedOwnerIdentitySnapshot, owners: set[str]) -> str | None:
    if len(owners) > 1:
        catalog.prefetch(owners)
        candidates = []
        for owner_id in sorted(owners):
            view = catalog._view(owner_id)
            local = owner_id.startswith("local/")
            candidates.append({
                "owner_id": owner_id, "open_id": view.get("open_id"),
                "login_username": view.get("user_id") if local else view.get("login_username"),
                "display_name": view.get("display_name"),
            })
        raise ManagedOwnerIdentityError(
            "OWNER_IDENTITY_AMBIGUOUS", 409, "该标识对应多个用户，未开始目标操作。",
            "请从候选清单选择规范 owner_id，或用 login_username:<账号名> 指定唯一登录账号。",
            details={"candidates": candidates},
        )
    return next(iter(owners), None)


def _login_matches(catalog, selector):
    owners = set()
    if feishu_owner := catalog._feishu_login_owner(selector):
        owners.add(feishu_owner)
    if selector.isascii() and (user := catalog._local_user(selector.lower())) is not None:
        owners.add("local/" + user.user_id)
    return owners


def _display_matches(catalog, display_name):
    owners = {_FEISHU_PREFIX + uid for uid, record in catalog._feishu_records.items()
              if record.display_name == display_name}
    return owners | catalog._local_display_matches(display_name)


def _valid_open_id(value: str) -> bool:
    return len(value) > 3 and value.startswith("ou_") and safe_path_segment(value) == value


def resolve_managed_owner_target(root: str | Path, target: str) -> str:
    """解析为规范 owner_id，存在性、授权及 CAS 仍由原操作边界核验。"""
    if type(target) is not str or not target.strip():
        raise ManagedOwnerIdentityError(
            "INVALID_OWNER_IDENTITY", 422, "目标必须是非空字符串。", _EXPLICIT_TARGET,
        )
    selector = target.strip()
    if selector.startswith(("local/", "providers/")):
        return _canonical_owner_id(selector)
    if selector.startswith("open_id:"):
        uid = selector.removeprefix("open_id:").strip()
        if _valid_open_id(uid):
            return _FEISHU_PREFIX + uid
        raise ManagedOwnerIdentityError(
            "INVALID_OWNER_IDENTITY", 422, "open_id 必须是有效的 ou_ 用户标识。", _EXPLICIT_TARGET,
        )
    catalog = ManagedOwnerIdentitySnapshot(root)
    if selector.startswith("login_username:"):
        owners = _login_matches(catalog, selector.removeprefix("login_username:").strip())
    elif target.startswith("display_name:") and target.removeprefix("display_name:").strip():
        owners = _display_matches(catalog, target.removeprefix("display_name:"))
    else:
        owners = _login_matches(catalog, selector)
        # 原始 open_id 区分大小写。别名有命中时，同时核对其与已有飞书 ID 的大小写冲突。
        alias_matches = bool(owners)
        if selector.lower().startswith("ou_") and (alias_matches or _valid_open_id(selector)):
            known = [uid for uid in catalog._feishu_records if uid.lower() == selector.lower()]
            open_ids = [*known, selector, selector.lower()] if alias_matches else [*known, selector]
            directories = set()
            for uid in dict.fromkeys(open_ids):
                directory = _direct_feishu_directory(catalog.root, uid) if _valid_open_id(uid) else None
                if directory is None or directory in directories:
                    continue
                directories.add(directory)
                if alias_matches or uid == selector:
                    owners.add(_FEISHU_PREFIX + uid)
        # 别名和显示名都是可变字段。无类型请求必须检查两种命中，防止同文案指向不同用户。
        owners.update(_display_matches(catalog, target))

    if owner := _single_target(catalog, owners):
        return owner
    raise ManagedOwnerIdentityError(
        "OWNER_IDENTITY_NOT_FOUND", 404, "未找到该受管用户标识。", _EXPLICIT_TARGET,
    )
