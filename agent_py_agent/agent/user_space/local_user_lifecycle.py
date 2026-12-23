# LLM: 生命周期沿原锁和CAS发布，入组/初始资格复核旧IM绑定；未完成物化或准入失败不得发布enabled。
# 模块用途: 实现普通本地账号与审计资格管理，保留原密码、启停、幂等及半成品恢复。
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from ..common.nofollow_fs import ensure_private_dir, open_directory_beneath, unlink_file_beneath
from ..path_access_policy import persona_sources_changed
from ..plugin_host.errors import HostAPIError
from ..plugin_host.owner_context import validate_local_user_id
from ..session_lock.passwords import hash_password, validate_password_policy, verify_password
from ..session_lock.store import CredentialUpdateError, SessionLockStore
from .local_user_channel_policy import reject_if_local_user_has_im_binding
from .local_user_store import LocalUser, parse_local_user
from .owner_quota import LocalUserQuotaLimits, OwnerQuotaUnavailable, seed_local_user_quota
from .owner_resolver import OwnerIdentity


# LLM: 只绑定领域操作来源，上游adapter另行核验宿主签发的调用；不能把本DTO当作授权。
# 类用途: 固定安装、激活和原幂等键。
@dataclass(frozen=True)
class LocalUserOperation:
    installation_ref: str
    activation_id: str
    idempotency_key: str

    # LLM: 类型和长度先于任何磁盘副作用，activation不得接受空值或宽松强转。
    # 函数用途: 校验内部操作标识的固定格式。
    def validate(self):
        if type(self.installation_ref) is not str or not 1 <= len(self.installation_ref) <= 200:
            raise HostAPIError("INVALID_SCHEMA")
        if type(self.activation_id) is not str or re.fullmatch(r"[0-9a-f]{64}", self.activation_id) is None:
            raise HostAPIError("INVALID_SCHEMA")
        if type(self.idempotency_key) is not str or re.fullmatch(r"[A-Za-z0-9_-]{16,128}", self.idempotency_key) is None:
            raise HostAPIError("INVALID_SCHEMA")

    # LLM: 索引不包含user_id或activation，防止换用户/换激活用同key另跑一次。
    # 函数用途: 计算安装和动作范围内稳定的原操作编号。
    def identifier(self, action):
        return digest([self.installation_ref, action, self.idempotency_key])


class LocalUserDeletionIncomplete(HostAPIError):
    """仅同一删除修订可续办；不把其他未确认的宿主操作改成可重放。"""

    def __init__(self, revision, cause):
        HostAPIError.__init__(self, "STORE_UNAVAILABLE", 503, "unknown",
                              f"账号已暂停使用，存储记录或目录尚未确认清理完毕。请核对账号和修订号 {revision}，再决定是否继续删除。")
        self.revision = revision
        self.exception_type = cause

    def to_payload(self):
        return {**HostAPIError.to_payload(self), "retryable": True, "expected_revision": self.revision}


# LLM: 回执包含原终态快照，重放不会重新执行；资源状态未观察时为None。
# 类用途: 返回已提交用户状态和幂等来源。
@dataclass(frozen=True)
class LocalUserResult:
    user: LocalUser
    operation_id: str
    replayed: bool = False
    resources_stopped: bool | None = None

    # LLM: 宿主便捷调用可解包为公开状态和重放标记，不把私有LocalUser密码散列交给界面。
    # 函数用途: 提供与命令侧二元返回约定一致的安全解包形式。
    def __iter__(self):
        yield self.user.public_view()
        yield self.replayed


# LLM: 使用规范JSON而非repr，输入摘要不暴露原键且稳定跨重启。
# 函数用途: 为操作意图及配额种子生成绑定摘要。
def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


# LLM: 保留原无密码操作摘要算法；密码先替换成固定摘要，规范JSON与索引从不接触原文。
# 函数用途: 为含密码的生命周期意图计算可重试、可冲突检测的摘要。
def _payload_hash(operation, payload):
    safe = dict(payload)
    if "password" in safe:
        safe["password_sha256"] = hashlib.sha256(str(safe.pop("password")).encode("utf-8")).hexdigest()
    return digest(safe)


# LLM: 复用原scrypt策略，其实现通过异常报告原因；校验及慢散列必须先于文件锁和物化。
# 函数用途: 拒绝非字符串或弱口令并生成私有密码散列。
def _validate_and_hash_password(password):
    if not isinstance(password, str) or not password:
        raise HostAPIError("INVALID_PASSWORD_POLICY", 400, message="密码必须是非空字符串。")
    try:
        reason = validate_password_policy(password)
        if reason is not None:
            raise ValueError(reason)
        return hash_password(password)
    except ValueError as exc:
        raise HostAPIError("INVALID_PASSWORD_POLICY", 400, message=str(exc)[:256]) from None


# LLM: 仅宿主已授权管理入口使用；namespace只绑定幂等来源，不伪装插件授权或替代上游管理员校验。
# 函数用途: 将宿主管理命令的幂等键转换为原事务使用的明确宿主来源。
def _host_operation(idempotency_key, actor_owner):
    owner = actor_owner or OwnerIdentity.local_main()
    if owner != OwnerIdentity.local_main():
        raise HostAPIError("CAPABILITY_DENIED", 403)
    return LocalUserOperation("host:local/main", digest(["host", "local/main"]), idempotency_key)


# LLM: 仅生成带UTC时区时间戳，不以本地时钟推断授权有效性。
# 函数用途: 记录账号发布和修订的审计时间。
def now_utc():
    return datetime.now(timezone.utc).isoformat()


# LLM: 上游提供无长等待的权威复查口；服务只管理本地事务，不代替请求队列或管理员授权。
# 类用途: 在同一原操作和账号修订上执行短生命周期事务。
class LocalUserLifecycle:
    # LLM: 构造冷且无文件副作用；取消回调只在发布停用后、所有锁外调用。
    # 函数用途: 绑定存储、提交复查和资源取消端口。
    def __init__(self, store, revalidate=None, stop_resources=None):
        self.store = store
        self.revalidate = revalidate
        self.stop_resources = stop_resources

    # LLM: 宿主传入的复查口必须检查原激活及grant，不接受插件自带回调或配置。
    # 函数用途: 在写事务入口和发布点重新检查来源仍有效。
    def check_authority(self):
        if self.revalidate is not None:
            self.revalidate()

    # LLM: 仅local/main，沿原操作→用户锁/CAS/回执；入组含重放先核历史IM绑定，发表前再核，撤组不受此门阻断。
    # 函数用途: 管理员为纯Web普通用户加入或撤销审计组资格，保留原幂等和审计记录。
    def set_audit_group_membership(self, user_id: str, *, in_audit_group: bool, actor_owner="local/main",
                                   expected_revision: int | None = None, reason: str = "",
                                   idempotency_key: str = "") -> dict:
        if actor_owner not in ("local/main", OwnerIdentity.local_main()):
            raise HostAPIError("AUDIT_GROUP_ADMIN_ONLY", 403)
        try:
            uid = validate_local_user_id(user_id.removeprefix("local/"))
        except (AttributeError, HostAPIError):
            raise HostAPIError("MANAGED_USER_SCOPE_DENIED", 403) from None
        if (type(in_audit_group) is not bool or type(reason) is not str or len(reason) > 256
                or type(idempotency_key) is not str or len(idempotency_key) > 128
                or expected_revision is not None and (type(expected_revision) is not int or expected_revision < 1)):
            raise HostAPIError("INVALID_SCHEMA")
        operation = _host_operation(digest([idempotency_key]) if idempotency_key else secrets.token_hex(32),
                                    OwnerIdentity.local_main())
        action = "users.local.audit_group.set"
        op_id = operation.identifier(action)
        intent = {"user_id": uid, "in_audit_group": in_audit_group,
                  "expected_revision": expected_revision, "reason": reason}
        self.check_authority()
        with self.store.locked(("local_users", "operations", op_id)):
            with self.store.locked(("local_users", f"{uid}.json")):
                record = self.store.read_record(uid)
                if record is not None and record["user"]["status"] == "deleting":
                    raise HostAPIError("USER_STATE_CONFLICT", 409, message="账号删除尚未完成，请先继续删除。")
                if record is None:
                    raise HostAPIError("MANAGED_USER_SCOPE_DENIED", 403)
                self.bind_operation(operation, action, intent)
                if in_audit_group:
                    reject_if_local_user_has_im_binding(self.store.root, uid)
                replay = self.replay(record, op_id)
                if replay is not None:
                    return replay.user.public_view() | {"replayed": True, "operation_id": op_id}
                user = parse_local_user(record["user"], uid)
                if expected_revision is not None and user.revision != expected_revision:
                    raise HostAPIError("REVISION_CONFLICT", 409)
                if user.status not in {"enabled", "disabled"}:
                    raise HostAPIError("USER_STATE_CONFLICT", 409)
                stamp = now_utc()
                record["user"].update(in_audit_group=in_audit_group, revision=user.revision + 1, updated_at=stamp,
                                      audit_group_updated_at=stamp, audit_group_updated_by="local/main")
                record["operations"][op_id] = dict(record["user"])
                record.setdefault("audit_events", []).append({"event": action, "actor_owner": "local/main",
                    "operation_id": op_id, "reason": reason, "revision": user.revision + 1, "at": stamp})
                self.check_authority()
                if in_audit_group:
                    reject_if_local_user_has_im_binding(self.store.root, uid)
                self.store.save(uid, record)
                return parse_local_user(record["user"], uid).public_view() | {"replayed": False, "operation_id": op_id}

    # LLM: 初始审计组仅管理员，创建/重放同样先核历史IM绑定；False沿旧幂等摘要，原密码/配额/actor合同不变。
    # 函数用途: 在原创建事务里设置密码和初始资格，阻止借新账号或创建回执绕过入组检查。
    def create(self, user_id, operation=None, *, display_name="", quota=None, quotas=None, password=None,
               idempotency_key=None, in_audit_group=False, actor_owner=None, options=None):
        if options:
            if set(options) - {"actor_owner", "quotas"}:
                raise TypeError("unsupported local user creation options")
            actor_owner = options.get("actor_owner", actor_owner)
            quotas = options.get("quotas", quotas)
        uid = validate_local_user_id(user_id)
        if type(in_audit_group) is not bool:
            raise HostAPIError("INVALID_SCHEMA")
        if in_audit_group and actor_owner not in (None, "local/main", OwnerIdentity.local_main()):
            raise HostAPIError("AUDIT_GROUP_ADMIN_ONLY", 403)
        actor = OwnerIdentity.local_main() if actor_owner == "local/main" else actor_owner
        operation = operation or _host_operation(idempotency_key, actor)
        operation.validate()
        password_hash = _validate_and_hash_password(password) if password is not None and password != "" else None
        if quotas is not None:
            if quota is not None:
                raise HostAPIError("INVALID_SCHEMA")
            quota = quotas
        display_name = "" if display_name is None else display_name
        if type(display_name) is not str or len(display_name) > 80:
            raise HostAPIError("INVALID_SCHEMA")
        try:
            limits = LocalUserQuotaLimits.parse(quota)
        except ValueError as exc:
            raise HostAPIError("INVALID_SCHEMA") from exc
        intent = {"user_id": uid, "display_name": display_name, "quota": limits.to_dict()}
        if password is not None:
            intent["password"] = password
        if in_audit_group:
            intent["in_audit_group"] = True
        op_id = operation.identifier("users.local.create")
        self.check_authority()
        with self.store.locked(("local_users", "operations", op_id)):
            with self.store.locked(("local_users", f"{uid}.json")):
                record = self.store.read_record(uid)
                if record is not None and record["user"]["status"] == "deleting":
                    raise HostAPIError("USER_STATE_CONFLICT", 409, message="账号删除尚未完成，请先继续删除。")
                self.bind_operation(operation, "users.local.create", intent)
                if in_audit_group:
                    reject_if_local_user_has_im_binding(self.store.root, uid)
                replay = self.replay(record, op_id)
                if replay is not None:
                    return replay
                record = self.begin(uid, record, op_id, display_name, password_hash, in_audit_group=in_audit_group)
                return self.provision(record, limits, op_id)

    # LLM: 密码先按任务合同去明文，再用同根私有密钥HMAC保护落盘摘要；用途前缀与会话签名隔离，非密码旧算法不变。
    # 函数用途: 固定原操作来源和安全输入摘要，既检测换密码重试也避免索引变成快速离线口令验证器。
    def bind_operation(self, operation, action, intent):
        op_id = operation.identifier(action)
        parts = ("local_users", "operations", f"{op_id}.json")
        binding = {"installation_ref": operation.installation_ref, "activation_id": operation.activation_id,
                   "action": action, "input_digest": _payload_hash(action, intent), "user_id": intent["user_id"]}
        if "password" in intent:
            from .user_auth import _session_secret
            self.check_authority()
            body = b"local-user-intent.v1\0" + action.encode("utf-8") + b"\0" + binding["input_digest"].encode("ascii")
            binding["input_digest"] = hmac.digest(_session_secret(self.store.root, create=True), body, "sha256").hex()
            binding["input_digest_scheme"] = "password-hmac-sha256.v1"
        existing = self.store.read_json(parts)
        if existing is None:
            self.check_authority()
            self.store.write_json(parts, binding)
        elif existing.get("activation_id") != operation.activation_id:
            raise HostAPIError("ACTIVATION_REVOKED", 409)
        elif existing != binding:
            raise HostAPIError("IDEMPOTENCY_CONFLICT", 409)

    # LLM: 原结果与账号状态同一文件，重放返回当时结果而不启动资源或重新写配额。
    # 函数用途: 查询已发布操作回执。
    def replay(self, record, op_id):
        if record is None or op_id not in record["operations"]:
            return None
        self.check_authority()
        raw = record["operations"][op_id]
        return LocalUserResult(parse_local_user(raw, record["user"]["user_id"]), op_id, True)

    # LLM: 不接管未登记目录，原操作恢复不覆盖密码或资格；初始资格的时间和管理员与账号同文件发表。
    # 函数用途: 保存包含可选密码、审计组资格及审计来源的创建中账号。
    def begin(self, uid, record, op_id, display_name, password_hash=None, *, in_audit_group=False):
        if record is not None:
            if record["provision"].get("operation_id") != op_id:
                raise HostAPIError("USER_EXISTS", 409)
            return record
        self._check_feishu_login_username(uid)
        homes = (self.store.owner_home(uid).home_dir, self.store.root / "owners" / "providers" / "local" / "users" / uid)
        if any(home.exists() or home.is_symlink() for home in homes):
            raise HostAPIError("USER_UNMANAGED", 409, message=(
                "同名用户目录已存在但未登记，未创建账号，也未改动目录。请保留原目录并换一个账号名，或取消创建。"))
        timestamp = now_utc()
        previous = self.store.deletion_receipt(uid)
        revision = previous["revision"] + 1 if previous else 1
        user = LocalUser(uid, "provisioning", revision, display_name, timestamp, timestamp, 1,
                         password_hash=password_hash, password_updated_at=timestamp if password_hash else None,
                         in_audit_group=in_audit_group, audit_group_updated_at=timestamp if in_audit_group else "",
                         audit_group_updated_by="local/main" if in_audit_group else "")
        record = {"schema": "local-user.v1", "user": asdict(user), "operations": {},
                  "provision": {"operation_id": op_id, "phase": "reserved"}}
        self.check_authority()
        self.store.save(uid, record)
        return record

    def _check_feishu_login_username(self, uid: str) -> None:
        # 调用者已持本地用户锁，飞书写入同名别名前必须先取得这把锁。
        try:
            db = SessionLockStore.open_existing(self.store.root)
            owner = db.user_id_for_login_username(uid)
        except FileNotFoundError:
            return
        except (OSError, sqlite3.Error) as exc:
            code = getattr(exc, "sqlite_errorname", type(exc).__name__)
            raise HostAPIError(
                "STORE_UNAVAILABLE", 503,
                message=f"无法核验飞书账号名（{code}），本地账号尚未创建。请联系管理员检查原密码库后重试。",
            ) from None
        if owner is not None:
            raise HostAPIError(
                "LOGIN_USERNAME_TAKEN", 409,
                message="该账号名已被飞书用户使用，本地账号尚未创建。请换一个账号名。",
            )

    # LLM: 逐项物化/读回后且初始审计资格再次通过IM门才发布enabled；失败保留原操作和半成品，不删除目录。
    # 函数用途: 发布已完成目录、策略和配额的账号；晚到历史绑定保留原失败恢复语义。
    def provision(self, record, limits, op_id):
        uid = record["user"]["user_id"]
        try:
            self.pin_network_seed(record)
            self.materialize_home(record)
            home = self.store.owner_home(uid).home_dir
            self.check_authority()
            seed_local_user_quota(self.store.root, home, limits)
            self.seed_policies(uid)
            if self.store.directory_identity(("owners", "local", uid)) != record["provision"]["home_identity"]:
                raise HostAPIError("STORE_UNAVAILABLE", 503)
            self.check_authority()
            if record["user"].get("in_audit_group") is True:
                reject_if_local_user_has_im_binding(self.store.root, uid)
            record["user"].update(status="enabled", updated_at=now_utc())
            record["provision"].update(phase="committed", quota_digest=digest(limits.to_dict()))
            record["operations"][op_id] = dict(record["user"])
            self.store.save(uid, record)
        except (OSError, HostAPIError, OwnerQuotaUnavailable) as exc:
            observed = self.store.read_record(uid)
            if observed is not None and op_id in observed["operations"]:
                return LocalUserResult(parse_local_user(observed["operations"][op_id], uid), op_id)
            record["user"]["status"] = "provision_failed"
            record["provision"]["phase"] = "failed"
            record["operations"].pop(op_id, None)
            self.store.save(uid, record)
            if isinstance(exc, HostAPIError):
                raise
            raise HostAPIError("STORE_UNAVAILABLE", 503) from exc
        return LocalUserResult(parse_local_user(record["user"], uid), op_id)

    # LLM: mkdir排他新建，已记录inode才可恢复；崩溃留下无归属目录时保持失败，不猜所有权。
    # 函数用途: 创建普通用户独立home并记录真实目录身份。
    def materialize_home(self, record):
        uid = record["user"]["user_id"]
        parent = self.store.root / "owners" / "local"
        ensure_private_dir(parent, canonical_root=self.store.root)
        if "home_identity" not in record["provision"]:
            descriptor = open_directory_beneath(self.store.root, ("owners", "local"), require_dir_fd=True)
            try:
                os.mkdir(uid, mode=0o700, dir_fd=descriptor)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            record["provision"]["home_identity"] = self.store.directory_identity(("owners", "local", uid))
            self.store.save(uid, record)
        actual = self.store.directory_identity(("owners", "local", uid))
        if actual != record["provision"]["home_identity"]:
            raise HostAPIError("STORE_UNAVAILABLE", 503)
        home = self.store.owner_home(uid).home_dir
        for name in ("workspace", "tasks", "memory", "data", "config", "tmp"):
            ensure_private_dir(home / name, canonical_root=self.store.root)

    # LLM: 先于目录物化把本次首次 network 块写进账号记录：管理员中途切换模板后，恢复只认当时钉住的块，不改写已写文件。
    #   审计组固定最小权限（不读模板）；旧版本未钉住而 permissions.json 已在时，按旧代码唯一会写的随包本地块钉住（旧骨架
    #   另由 seed_policies 接受）。模板不可读时在任何目录副作用之前失败，账号留 provision_failed，修复后同一幂等键重试。
    # 函数用途: 确定并持久化本次创建的 permissions.json network 块。
    def pin_network_seed(self, record):
        from .new_owner_network_defaults import (
            NetworkDefaultsUnavailable,
            local_user_network_block,
            packaged_network_templates,
        )

        provision = record["provision"]
        if "network_seed" in provision:
            return
        uid = record["user"]["user_id"]
        if self.store.read_json(("owners", "local", uid, "permissions.json")) is not None:
            block = packaged_network_templates()["local"]
        else:
            try:
                block = local_user_network_block(self.store.root, in_audit_group=record["user"].get("in_audit_group") is True)
            except NetworkDefaultsUnavailable as exc:
                raise HostAPIError(exc.code, 503, message=(
                    "新用户网络默认模板不可读，账号未启用、未写 permissions.json。"
                    "请管理员修复或经 /admin/network-policies/defaults/update 重写模板后，用同一幂等键重试创建。")) from None
        provision["network_seed"] = block
        self.store.save(uid, record)

    # LLM: 账号记录里钉住的块须仍是规范模板（篡改即按存储不可用失败）；缺钉住的旧调用沿用改动前的随包本地块。
    # 函数用途: 读出本次创建应写入的 permissions.json network 块。
    def _pinned_network_seed(self, uid):
        from .new_owner_network_defaults import (
            NetworkDefaultsUpdateError,
            normalize_network_template,
            packaged_network_templates,
        )

        record = self.store.read_record(uid)
        block = None if record is None else record["provision"].get("network_seed")
        if block is None:
            return packaged_network_templates()["local"]
        try:
            if normalize_network_template(block, "network_seed") == block:
                return block
        except NetworkDefaultsUpdateError:
            pass
        raise HostAPIError("STORE_UNAVAILABLE", 503)

    # LLM: 只种当前普通用户策略，已有不同策略不覆盖；权限不继承local/main或全局full-access。
    #   network 块取本次创建钉住的模板块（审计组恒为最小权限），恢复时只接受这一块或旧骨架，不按当前模板改写。
    # 函数用途: 物化并核对受限权限、工具策略和独立维护状态。
    def seed_policies(self, uid):
        policies = {
            "permissions.json": {"schema_version": "permissions.v1", "filesystem": {"access_mode": "workspace-write"},
                                 "network": self._pinned_network_seed(uid)},
            "tool_policy.json": {"schema_version": "tool-policy.v1", "disabled_tools": []},
            "skill_policy.json": {"schema_version": "skill-policy.v1", "disabled_skills": []},
            "owner_status.json": {"schema_version": "owner-status.v1", "status": "active"},
        }
        for name, policy in policies.items():
            parts = ("owners", "local", uid, name)
            accepted = (policy,)
            if name == "permissions.json":
                # 已写入旧骨架但未完成登记的用户仍可按原字节恢复。
                accepted += (policy | {"network": {"enabled": False}},)
            existing = self.store.read_json(parts)
            if existing is None:
                self.store.write_json(parts, policy)
            elif existing not in accepted:
                raise HostAPIError("STORE_UNAVAILABLE", 503)
            if self.store.read_json(parts) != (policy if existing is None else existing):
                raise HostAPIError("STORE_UNAVAILABLE", 503)

    def delete(self, user_id, *, actor_owner, expected_revision, running_work):
        """原账号锁串行提交。先以修订封住所有新工作；重试只能接续同一归档。"""
        uid = validate_local_user_id(user_id)
        if actor_owner != OwnerIdentity.local_main() or not callable(self.revalidate):
            raise HostAPIError("ADMIN_CONTROL_DENIED", 403)
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 1):
            raise HostAPIError("INVALID_SCHEMA")
        self.check_authority()
        with self.store.locked(("local_users", f"{uid}.json")):
            self.check_authority()
            record = self.store.read_record(uid)
            if record is None:
                previous = self.store.deletion_receipt(uid)
                if previous is None:
                    raise HostAPIError("USER_NOT_FOUND", 404, message="未找到已登记的本地账号，请核对用户名。")
                return {**previous, "status": "already_deleted", "message": "账号已删除，无需重复操作。"}
            user = parse_local_user(record["user"], uid)
            if user.status != "deleting":
                if expected_revision != user.revision:
                    raise HostAPIError("REVISION_CONFLICT", 409, message="账号已变更，请重新确认目标账号再决定是否删除。")
                identity = self._home_identity(("owners", "local", uid))
                if identity is not None and identity != record["provision"].get("home_identity"):
                    raise HostAPIError("USER_STATE_CONFLICT", 409, message="用户目录已被替换，未删除。请先核实原目录归属。")
                if user.has_running_work or running_work(uid):
                    raise HostAPIError("USER_HAS_RUNNING_WORK", 409,
                        message=("该账号尚有排队或运行中的工作，未删除。请选择先停用账号，等待在途工作停止后再删除，或保留账号。"
                                 if user.status != "disabled" else
                                 "账号已停用，仍有工作未结束，未删除。请等待在途工作停止后再删除，或保留账号。"))
                self.check_authority()
                record["deletion"] = {"source": identity, "key": secrets.token_hex(16)}
                record["user"].update(status="deleting", revision=user.revision + 1, updated_at=now_utc())
                self.store.save(uid, record)
            elif expected_revision not in (user.revision, user.revision - 1):
                raise HostAPIError("REVISION_CONFLICT", 409, message=(
                    "账号正在删除，但修订号已变更，本次未继续清理。请核对账号及最新修订号，再决定是否继续删除。"))
            revision = record["user"]["revision"]
            try:
                archive = self._archive_home(uid, record["deletion"])
                self._purge_login(uid, record)
                skipped = self._purge_operations(uid)
                receipt = {"revision": revision, "archive": archive, "operation_files_skipped": skipped,
                           "feishu_login_mapping_cleared": record["deletion"].get("had_feishu_login", False)}
                self.store.write_json(("local_users", "deleted", f"{uid}.json"), receipt)
                unlink_file_beneath(self.store.root, ("local_users", f"{uid}.json"))
                from . import kept_files

                owner_home = self.store.root / "owners/local" / uid
                kept_files.close_connections(owner_home, scope="user")
                persona_sources_changed(owner_home)
            except (OSError, ValueError, sqlite3.Error, CredentialUpdateError) as error:
                failure = LocalUserDeletionIncomplete(revision, type(error).__name__)
                logging.getLogger(__name__).warning("账号删除未确认完成",
                    extra={"exception_type": failure.exception_type, "expected_revision": revision})
                raise failure from None
            message = "账号已删除。" + ("用户目录已归档。" if archive else "")
            if receipt["feishu_login_mapping_cleared"]:
                message += "已解除飞书用户的同名登录映射，保留其独立账号。"
            if skipped:
                message += f"已跳过 {skipped} 份无法核实归属的操作记录，原文件保留。"
            return {**receipt, "status": "deleted", "message": message}

    def _home_identity(self, parts):
        try:
            return self.store.directory_identity(parts)
        except FileNotFoundError:
            return None

    def _archive_home(self, uid, deletion):
        expected, key = deletion["source"], deletion["key"]
        if not re.fullmatch("[0-9a-f]{32}", key):
            raise ValueError("invalid archive id")
        source, destination = ("owners", "local"), ("local_users", "archive", uid)
        archived = self._home_identity((*destination, key))
        if archived is None and expected is not None:
            self._move_home(uid, destination, key, expected)
        elif archived != expected:
            raise ValueError("archive identity changed")
        # 只有原件已按设备/inode 验明归档（或起初就没有原件）才允许隔离迟到目录。
        # 不覆盖原归档、不复用旧文件名，移动前后中断都可按原进度再入。
        late = self._home_identity((*source, uid))
        if late is not None:
            self._move_home(uid, destination, f"{key}-late-{secrets.token_hex(16)}", late)
        return "/".join((*destination, key)) if expected is not None else ""

    def _move_home(self, uid, destination, key, expected):
        root = self.store.root
        ensure_private_dir(root.joinpath(*destination), canonical_root=root)
        src = open_directory_beneath(root, ("owners", "local"), require_dir_fd=True)
        try:
            dst = open_directory_beneath(root, destination, require_dir_fd=True)
            try:
                stat = os.stat(uid, dir_fd=src, follow_symlinks=False)
                if [stat.st_dev, stat.st_ino] != expected or self._home_identity((*destination, key)) is not None:
                    raise ValueError("owner home changed")
                os.rename(uid, key, src_dir_fd=src, dst_dir_fd=dst)
                os.fsync(dst)
                os.fsync(src)
            finally:
                os.close(dst)
        finally:
            os.close(src)
        if self._home_identity((*destination, key)) != expected:
            raise ValueError("archive missing")

    def _purge_login(self, uid, record):
        from .totp_sso_auth import TotpSSOAuthService

        root = self.store.root
        if self._home_identity(("local_users_auth",)) is not None:
            with TotpSSOAuthService(root)._locked():
                unlink_file_beneath(root, ("local_users_auth", f"{uid}.json"))
                unlink_file_beneath(root, ("local_users_auth", ".keys", f"{uid}.key"))
        try:
            db = SessionLockStore.open_existing(root)
        except FileNotFoundError:
            return
        # 不删除飞书用户或其独立密码。账号名预留与本事务共用本地账号锁。
        subject = db.user_id_for_login_username(uid)
        if subject is not None:
            snapshot = db.credential_snapshot(subject)
            if snapshot.login_username and snapshot.login_username.lower() == uid:
                # SQLite 提交后若在落回执前退出，重试仍须说明另一个账号的登录映射已解除。
                if not record["deletion"].get("had_feishu_login"):
                    record["deletion"]["had_feishu_login"] = True
                    self.store.save(uid, record)
                SessionLockStore.open_existing(root, read_only=False).write_credentials(
                    subject, expected=snapshot, clear_username=True)

    def _purge_operations(self, uid):
        # 旧版在账号发布前也会留下独立操作索引，故不能只删成功回执里出现的键。
        root, parts = self.store.root, ("local_users", "operations")
        try:
            directory = open_directory_beneath(root, parts, require_dir_fd=True)
        except FileNotFoundError:
            return 0
        skipped = 0
        try:
            owned = []
            with os.scandir(directory) as entries:
                for entry in entries:
                    if not re.fullmatch(r"[0-9a-f]{64}\.json", entry.name):
                        continue
                    path = (*parts, entry.name)
                    try:
                        binding = self.store.read_json(path)
                    except HostAPIError as error:
                        if error.code != "STORE_UNAVAILABLE":
                            raise
                        # 只能移除归属可证的索引。另一账号的撕裂记录不阻塞本次删除。
                        skipped += 1
                        continue
                    if binding is None:
                        continue
                    if not isinstance(binding.get("user_id"), str):
                        skipped += 1
                    elif binding["user_id"] == uid:
                        owned.append(path)
            for path in owned:
                unlink_file_beneath(root, path)
        finally:
            os.close(directory)
        return skipped

    # LLM: 可省CAS仅供已授权宿主管理，原插件传入int不变；停用修订仍先于锁外取消。
    # 函数用途: 禁止用户新工作，省略修订时在同一用户锁内读取当前值。
    def disable(self, user_id, expected_revision=None, operation=None, reason="", *, idempotency_key=None, actor_owner=None):
        operation = operation or _host_operation(idempotency_key, actor_owner)
        result = self.change_status(user_id, expected_revision, operation, "disabled", reason)
        if not result.replayed and self.stop_resources is not None:
            self.stop_resources(user_id, result.user.revision)
        return result

    # LLM: 仅disabled可启用；省略CAS仍在原锁内读取，插件显式修订与撤销fence保持。
    # 函数用途: 允许已停用用户提交新工作，不复活旧修订。
    def enable(self, user_id, expected_revision=None, operation=None, *, idempotency_key=None, actor_owner=None):
        operation = operation or _host_operation(idempotency_key, actor_owner)
        return self.change_status(user_id, expected_revision, operation, "enabled")

    # LLM: 重放先于CAS；None明确表示锁内当前修订，其余仍严格int和原合法前态，状态回执同文件提交。
    # 函数用途: 在原操作和用户短锁下执行一次启停转换。
    def change_status(self, user_id, expected_revision, operation, status, reason=""):
        uid = validate_local_user_id(user_id)
        operation.validate()
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 1):
            raise HostAPIError("INVALID_SCHEMA")
        if type(reason) is not str or len(reason) > 256:
            raise HostAPIError("INVALID_SCHEMA")
        action = "users.local.disable" if status == "disabled" else "users.local.enable"
        op_id = operation.identifier(action)
        intent = {"user_id": uid, "expected_revision": expected_revision, "reason": reason}
        self.check_authority()
        with self.store.locked(("local_users", "operations", op_id)):
            with self.store.locked(("local_users", f"{uid}.json")):
                record = self.store.read_record(uid)
                if record is not None and record["user"]["status"] == "deleting":
                    raise HostAPIError("USER_STATE_CONFLICT", 409, message="账号删除尚未完成，请先继续删除。")
                if record is None:
                    raise HostAPIError("USER_NOT_FOUND", 404)
                self.bind_operation(operation, action, intent)
                replay = self.replay(record, op_id)
                if replay is not None:
                    return replay
                user = parse_local_user(record["user"], uid)
                if expected_revision is not None and user.revision != expected_revision:
                    raise HostAPIError("REVISION_CONFLICT", 409)
                previous = "enabled" if status == "disabled" else "disabled"
                if user.status != previous:
                    raise HostAPIError("USER_STATE_CONFLICT", 409)
                self.check_authority()
                record["user"].update(status=status, revision=user.revision + 1, updated_at=now_utc())
                record["operations"][op_id] = dict(record["user"])
                self.store.save(uid, record)
                return LocalUserResult(parse_local_user(record["user"], uid), op_id)

    # LLM: 密码慢散列在锁外；原操作索引和用户原子文件承载CAS、回执、审计，重放不重新改密码。
    # 函数用途: 为已有普通用户设置或重置密码并使历史修订会话失效。
    def set_password(self, uid, *, password, expected_revision=None, idempotency_key,
                     actor_owner=None, operation=None):
        user_id = validate_local_user_id(uid)
        password_hash = _validate_and_hash_password(password)
        operation = operation or _host_operation(idempotency_key, actor_owner)
        operation.validate()
        action = "users.local.password.set"
        op_id = operation.identifier(action)
        intent = {"user_id": user_id, "password": password, "expected_revision": expected_revision}
        self.check_authority()
        with self.store.locked(("local_users", "operations", op_id)):
            with self.store.locked(("local_users", f"{user_id}.json")):
                record = self.store.read_record(user_id)
                if record is not None and record["user"]["status"] == "deleting":
                    raise HostAPIError("USER_STATE_CONFLICT", 409, message="账号删除尚未完成，请先继续删除。")
                if record is None:
                    raise HostAPIError("USER_NOT_FOUND", 404)
                self.bind_operation(operation, action, intent)
                replay = self.replay(record, op_id)
                if replay is not None:
                    return replay.user.public_view(), True
                user = parse_local_user(record["user"], user_id)
                if expected_revision is not None and (type(expected_revision) is not int or user.revision != expected_revision):
                    raise HostAPIError("REVISION_CONFLICT", 409)
                if user.status not in {"enabled", "disabled"}:
                    raise HostAPIError("USER_STATE_CONFLICT", 409)
                timestamp = now_utc()
                record["user"].update(password_hash=password_hash, password_updated_at=timestamp,
                                      revision=user.revision + 1, updated_at=timestamp)
                record["operations"][op_id] = dict(record["user"])
                record.setdefault("audit_events", []).append({"event": action, "user_id": user_id,
                    "actor_owner": asdict(actor_owner or OwnerIdentity.local_main()), "operation_id": op_id,
                    "revision": user.revision + 1, "at": timestamp})
                self.check_authority()
                self.store.save(user_id, record)
                return parse_local_user(record["user"], user_id).public_view(), False

    # LLM: 使用原enabled状态、home身份及维护闸门，不接受未知或弱类型密码；只读且不物化账号。
    # 函数用途: 校验本地用户密码并返回当前有效账号，统一未知用户与密码错误的公开原因。
    def verify_user_password(self, uid, password):
        user_id = validate_local_user_id(uid)
        user = self.store.read_user(user_id)
        if user is None:
            raise HostAPIError("INVALID_CREDENTIALS", 401, message="invalid user_id or password")
        self.store.require_enabled(user_id)
        if not user.password_hash or not isinstance(password, str) or not verify_password(password, user.password_hash):
            raise HostAPIError("INVALID_CREDENTIALS", 401, message="invalid user_id or password")
        self.store.require_enabled(user_id, user.revision)
        return user
