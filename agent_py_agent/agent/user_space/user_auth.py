# LLM: 原账号/session仍唯一权威；本地MFA和SSO配置版本进入原指纹，IdP验证必须来自可信协议端口。
# 模块用途: 为普通用户签发有限会话，统一执行第二因素并复核当前账号和认证撤销状态。
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from math import ceil
from pathlib import Path
from types import SimpleNamespace

from ..common.json_io import jsonl_lines
from ..common.nofollow_fs import (
    open_directory_beneath,
    read_bytes_beneath,
    write_bytes_atomic_beneath,
)
from ..common.path_segments import safe_path_segment
from ..plugin_host.errors import HostAPIError
from ..plugin_host.owner_context import reject_constant, unique_object, validate_local_user_id
from ..session_lock.service import UnlockService
from ..session_lock.store import CredentialSnapshot, SessionLockStore
from .admin_channel_identity import AdminIdentityStoreError, list_admin_channel_identities
from .identity_store import ProviderIdentityRecord
from .local_user_channel_policy import require_local_user_channel
from .local_user_lifecycle import LocalUserLifecycle
from .local_user_store import LocalUserStore
from .owner_admin_controls import read_owner_admin_controls
from .owner_resolver import OwnerIdentity, resolve_owner_home

_SECRET_PARTS = ("local_users", ".auth_session_secret")
_TOKEN_FIELDS = frozenset({"schema", "principal_id", "account_source", "owner_provider", "owner_kind", "owner_id",
                           "revision", "issued_at", "expires_at", "credential_fingerprint", "tenant_or_app_key"})
_SERVICE_LOCK = threading.Lock()
_FEISHU_PRINCIPAL_PREFIX = "providers/feishu/users/"
_FEISHU_LOGIN_GUIDANCE = (
    "飞书用户请使用在飞书私聊设置的『登录账号名 + 飞书解锁密码』登录；"
    "如尚未设置账号名，请先在飞书私聊发送任意消息或 /account 完成设置。"
)
_FEISHU_OWNER_DENIALS = frozenset({
    "USER_DISABLED", "USER_NOT_FOUND", "IDENTITY_NOT_FOUND", "MANAGED_USER_WEB_ONLY_CHANNEL_RESTRICTED",
})


def _require_feishu_unlocked(service, uid):
    remaining = service.lockout_remaining(uid)
    if remaining > 0:
        raise HostAPIError("ACCOUNT_LOCKED", 403,
                           message=f"飞书解锁密码尝试次数过多。请等待 {ceil(remaining)} 秒后重试。")


def _check_feishu_lockout(root, uid):
    with _SERVICE_LOCK:
        try:
            service = UnlockService(SessionLockStore.open_existing(root))
            _require_feishu_unlocked(service, uid)
        except (OSError, sqlite3.Error) as exc:
            raise _feishu_store_unavailable(exc) from None


def _unlock_feishu_user(root, uid, password, *, expected, verify_only=False):
    """Gateway 与飞书各自运行，原私聊锁库提供同一份失败计数和凭据。"""
    with _SERVICE_LOCK:
        try:
            service = UnlockService(SessionLockStore.open_existing(root, read_only=False))
            _require_feishu_unlocked(service, uid)
            if verify_only:
                return service.verify_only(uid, password, expected=expected)
            return service.unlock(uid, password, expected=expected)
        except (OSError, sqlite3.Error) as exc:
            raise _feishu_store_unavailable(exc) from None


# LLM: DTO不提供管理员标志或执行许可，token不进入repr；公开会话仅供新入口运输，再由原授权链求交。
# 类用途: 返回已认证普通用户的稳定身份和有期限的签名会话。
@dataclass(frozen=True)
class AuthenticatedUserSession:
    principal_id: str
    account_source: str
    effective_owner: OwnerIdentity
    owner_id: str
    display_name: str
    revision: int
    issued_at: int
    expires_at: int
    session_token: str = field(repr=False)
    open_id: str | None = None
    login_username: str | None = None

    # LLM: 仅显式会话字段可公开，不含密码散列、HMAC密钥或owner目录。
    # 函数用途: 给插件登录响应提供闭合的安全投影。
    def public_view(self):
        data = {"principal_id": self.principal_id, "account_source": self.account_source, "owner_id": self.owner_id,
                "display_name": self.display_name, "revision": self.revision, "issued_at": self.issued_at,
                "expires_at": self.expires_at, "session_token": self.session_token}
        if self.account_source == "feishu":
            data.update(open_id=self.open_id, login_username=self.login_username)
        return data


# LLM: 私有凭据快照不进入返回或日志；current每次重新读取，不能作为长期授权缓存。
# 类用途: 把同一次账号解析的owner、修订与密码散列交给认证函数。
@dataclass(frozen=True)
class _Credential:
    principal_id: str
    owner: OwnerIdentity
    display_name: str = field(compare=False)
    revision: int
    password_hash: str = field(repr=False)
    im_snapshot: CredentialSnapshot | None = field(default=None, repr=False)


# LLM: 仅密码散列的指纹进入签名载荷，用于检测原IM库改密；不是密码明文或快速密码摘要。
# 函数用途: 生成凭据状态的不可逆校验指纹。
def _fingerprint(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


# LLM: 输入不做路径清洗或姓名匹配，允许的命名空间前缀必须与来源完全一致。
# 函数用途: 把来源限定的登录编号转换为原账号的准确稳定ID。
def _subject(account_source, user_id):
    if type(account_source) is not str or account_source not in {"local", "feishu"} or type(user_id) is not str:
        raise HostAPIError("INVALID_SCHEMA")
    prefix = "local/" if account_source == "local" else _FEISHU_PRINCIPAL_PREFIX
    uid = user_id.removeprefix(prefix)
    if account_source == "local":
        return validate_local_user_id(uid)
    if not uid or safe_path_segment(uid) != uid:
        raise HostAPIError("INVALID_SCHEMA")
    return uid


def _invalid_feishu_credentials():
    return HostAPIError("INVALID_CREDENTIALS", 401, message=_FEISHU_LOGIN_GUIDANCE)


def _feishu_store_unavailable(error):
    return HostAPIError("STORE_UNAVAILABLE", 503,
                        message=f"无法核验飞书凭据库（{type(error).__name__}）。请联系管理员检查私聊锁数据库后重试。")


def _feishu_login_subject(root, value, *, alias_only=False):
    """解析 Web 输入并冻结别名归属。已签发会话始终按稳定主体复核。"""
    if type(value) is not str:
        raise HostAPIError("INVALID_SCHEMA")
    if not alias_only and value.startswith(_FEISHU_PRINCIPAL_PREFIX):
        return _subject("feishu", value), None
    direct = not alias_only and len(value) > 3 and value.startswith("ou_") and safe_path_segment(value) == value
    try:
        with _SERVICE_LOCK:
            store = SessionLockStore.open_existing(root)
            if direct and store.credential_snapshot(value).password_hash:
                return value, None
            uid = store.user_id_for_login_username(value)
    except FileNotFoundError:
        uid = None
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise _feishu_store_unavailable(exc) from None
    if uid:
        return _subject("feishu", uid), value.strip().lower()
    if direct:
        return value, None
    raise _invalid_feishu_credentials()


# LLM: 不创建目录，目录链使用原no-follow打开；原维护状态及当前admin_controls任一拒绝均阻止认证。
# 函数用途: 复核规范owner确实存在且没有被管理员停用。
def _require_live_owner(root, owner):
    home = resolve_owner_home(root, owner)
    try:
        descriptor = open_directory_beneath(root, home.home_dir.relative_to(root).parts, require_dir_fd=True)
        os.close(descriptor)
    except FileNotFoundError:
        raise HostAPIError("IDENTITY_NOT_FOUND", 404, message="Feishu user has not connected via IM yet") from None
    except OSError:
        raise HostAPIError("STORE_UNAVAILABLE", 503) from None
    store = LocalUserStore(root)
    parts = home.home_dir.relative_to(root).parts
    status = store.read_json((*parts, "owner_status.json"))
    if status is not None and status.get("status") != "active":
        raise HostAPIError("USER_DISABLED", 403)
    store.read_json((*parts, "tool_policy.json"))
    controls = read_owner_admin_controls(SimpleNamespace(owner_tool_policy_json=home.tool_policy_json))
    if controls.get("source") == "unreadable":
        raise HostAPIError("STORE_UNAVAILABLE", 503)
    if controls.get("disabled", False) is not False:
        raise HostAPIError("USER_DISABLED", 403)
    return home


# LLM: 原IM密码按uid而非tenant索引；同uid跨tenant映射不同owner一律拒绝，即使显式选tenant，防凭据跨域。
# 函数用途: 读取原飞书索引的最新准确主体，坏行或跨owner歧义失败关闭，不按显示名关联。
def _feishu_record(root, uid, tenant):
    try:
        data = read_bytes_beneath(root, ("identity", "provider_identity", "feishu.jsonl"),
                                  max_bytes=2097152, require_dir_fd=True)
        rows = {}
        for line in jsonl_lines(data.decode("utf-8") if data is not None else ""):
            if not line.strip():
                continue
            row = json.loads(line, object_pairs_hook=unique_object, parse_constant=reject_constant)
            if type(row) is not dict:
                raise ValueError("invalid identity")
            if row.get("provider_subject_id") == uid:
                key = row.get("tenant_or_app_key", "")
                if type(key) is not str:
                    raise ValueError("invalid tenant")
                rows[key] = row
    except (OSError, ValueError, TypeError, RecursionError):
        raise HostAPIError("STORE_UNAVAILABLE", 503) from None
    bindings = {(record.provider, record.owner_kind, record.owner_id)
                for value in rows.values() for record in (ProviderIdentityRecord.from_dict(value),)}
    if len(bindings) > 1:
        raise HostAPIError("IDENTITY_AMBIGUOUS", 409)
    if tenant:
        if tenant not in rows:
            raise HostAPIError("IDENTITY_NOT_FOUND", 404)
        return rows[tenant]
    if len(rows) > 1:
        raise HostAPIError("IDENTITY_AMBIGUOUS", 409)
    return next(iter(rows.values()), None)


# LLM: provider身份为绑定权威，旧local/user绑定也必须先过纯Web门；管理员仍拒普通登录。
# 函数用途: 将飞书准确身份绑定解析成原有普通owner。
def _feishu_owner(root, uid, row):
    try:
        if any(item.channel == "feishu" and item.user_id == uid for item in list_admin_channel_identities(root)):
            raise HostAPIError("ADMIN_OWNER_FORBIDDEN", 403)
    except AdminIdentityStoreError:
        raise HostAPIError("STORE_UNAVAILABLE", 503) from None
    if row is None:
        return OwnerIdentity.provider_user("feishu", uid)
    if row.get("status", "active") != "active":
        raise HostAPIError("USER_DISABLED", 403, message="provider identity is not active")
    record = ProviderIdentityRecord.from_dict(row)
    require_local_user_channel(record, "feishu")
    if record.provider == "local" and record.owner_kind == "main":
        raise HostAPIError("ADMIN_OWNER_FORBIDDEN", 403)
    if record.owner_kind != "user" or not record.owner_id or safe_path_segment(record.owner_id) != record.owner_id:
        raise HostAPIError("STORE_UNAVAILABLE", 503)
    if record.provider == "local":
        if record.owner_id == "main":
            raise HostAPIError("ADMIN_OWNER_FORBIDDEN", 403)
        return OwnerIdentity.local_user(validate_local_user_id(record.owner_id))
    if record.provider != "feishu":
        raise HostAPIError("STORE_UNAVAILABLE", 503)
    return OwnerIdentity.provider_user("feishu", record.owner_id)


# LLM: 原SessionLockStore构造为read_only，不迁移/创建密码库；修订绑定原凭据及身份，不维护第二密码账。
# 函数用途: 读取飞书原IM密码和已绑定owner，形成仅供本次验证的内部快照。
def _feishu_credential(root, uid, tenant, *, login_username=None):
    # 别名必须与同一凭据快照相符，避免在换绑后检查旧主体的状态或尝试次数。
    stored = _im_credential_snapshot(root, uid) if login_username is not None else None
    if stored is not None and (stored.login_username != login_username or not stored.password_hash):
        raise _invalid_feishu_credentials()
    row = _feishu_record(root, uid, tenant)
    owner = _feishu_owner(root, uid, row)
    _require_live_owner(root, owner)
    local_revision = 0
    if owner.provider == "local":
        local_revision = LocalUserStore(root).require_enabled(owner.owner_id).revision
    if stored is None:
        stored = _im_credential_snapshot(root, uid)
    if not stored.password_hash:
        raise HostAPIError("PASSWORD_NOT_CONFIGURED", 401)
    _check_feishu_lockout(root, uid)
    facts = [row, local_revision, _fingerprint(stored.password_hash)]
    # 已清空的别名也带代次，防止旧 token 在清空或改回原名后恢复有效。
    if stored.login_username is not None or stored.username_revision:
        observed = row or {}
        facts[0] = [
            uid, observed.get("tenant_or_app_key", ""), owner.provider, owner.owner_kind, owner.owner_id,
            observed.get("canonical_user_id", ""), observed.get("status", "active"),
        ]
        facts.extend((stored.login_username, stored.username_revision))
    binding = json.dumps(facts, sort_keys=True, separators=(",", ":"))
    revision = int.from_bytes(hashlib.sha256(binding.encode()).digest()[:8], "big") & (2**63 - 1)
    return _Credential(_FEISHU_PRINCIPAL_PREFIX + uid, owner, str((row or {}).get("display_name") or uid),
                       revision or 1, stored.password_hash, stored)


# LLM: 原库读取前只核父链与普通单链接元数据；实际hash及库格式由原只读Store核验，缺库与坏库分别报告。
# 函数用途: 安全读取原IM密码，不跟随密码库符号链接或创建数据库。
def _im_credential_snapshot(root, uid):
    try:
        with _SERVICE_LOCK:
            return SessionLockStore.open_existing(root).credential_snapshot(uid)
    except FileNotFoundError:
        raise HostAPIError("PASSWORD_NOT_CONFIGURED", 401) from None
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise _feishu_store_unavailable(exc) from None


def _im_password(root, uid):
    return _im_credential_snapshot(root, uid).password_hash


# LLM: 仅可信SSO或已验签session可读无本地密码账号，默认密码登录仍拒绝；账号启停及Owner门不变。
# 函数用途: 取得原账号同一修订的认证快照，不创建另一账号或密码库。
def _current_credential(root, source, uid, tenant, *, allow_passwordless=False):
    if source == "feishu":
        return _feishu_credential(root, uid, tenant)
    store = LocalUserStore(root)
    user = store.read_user(uid)
    if user is None:
        raise HostAPIError("INVALID_CREDENTIALS", 401, message="invalid user_id or password")
    user = store.require_enabled(uid, user.revision)
    _require_live_owner(root, user.owner)
    if not user.password_hash and not allow_passwordless:
        raise HostAPIError("INVALID_CREDENTIALS", 401)
    return _Credential("local/" + uid, user.owner, user.display_name, user.revision, user.password_hash)


# LLM: 只有成功验密才可create；原文件锁序列化并发首建，no-follow私有原子写且绝不覆盖已有有效密钥。
# 函数用途: 读取或一次性创建当前根的32字节HMAC密钥，验证失败不产生文件。
def _session_secret(root, *, create=False):
    try:
        data = read_bytes_beneath(root, _SECRET_PARTS, max_bytes=32, require_dir_fd=True)
        if data is None and create:
            with LocalUserStore(root).locked(_SECRET_PARTS):
                data = read_bytes_beneath(root, _SECRET_PARTS, max_bytes=32, require_dir_fd=True)
                if data is None:
                    data = secrets.token_bytes(32)
                    write_bytes_atomic_beneath(root, _SECRET_PARTS, data)
        if data is None:
            raise HostAPIError("INVALID_SESSION", 401)
        if len(data) != 32:
            raise HostAPIError("STORE_UNAVAILABLE", 503)
        return data
    except (OSError, ValueError) as exc:
        if isinstance(exc, HostAPIError):
            raise
        raise HostAPIError("STORE_UNAVAILABLE", 503) from None


# LLM: 使用无padding的规范URL安全Base64；只编码非秘密签名载荷和MAC。
# 函数用途: 生成紧凑的会话传输片段。
def _encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


# LLM: 拒绝宽松Base64别名及非法编码，长度上限由原token读取入口统一约束。
# 函数用途: 将规范会话片段还原为字节用于验签。
def _decode(text):
    data = base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
    if _encode(data) != text:
        raise ValueError("invalid token encoding")
    return data


# LLM: 密码先验证，当前MFA由唯一签发端强制核验；不因增加SSO入口而放宽原账号和凭据门。
# 函数用途: 验证主因素，再经第二因素和认证版本栅栏签发普通会话。
def authenticate_user(root: Path, *, account_source: str, password: str, user_id: str | None = None,
                      login_username: str | None = None, tenant_or_app_key: str = "", ttl_seconds: int = 86400,
                      totp_code: str | None = None) -> AuthenticatedUserSession:
    root = Path(root).resolve()
    if ((user_id is None) == (login_username is None)
            or type(account_source) is not str
            or (login_username is not None and account_source != "feishu")):
        raise HostAPIError("INVALID_SCHEMA", message="请只填写 user_id 或 login_username；login_username 仅用于飞书登录。")
    if type(tenant_or_app_key) is not str or len(tenant_or_app_key) > 256:
        raise HostAPIError("INVALID_SCHEMA")
    if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 604800:
        raise HostAPIError("INVALID_SCHEMA")
    if account_source == "feishu":
        if login_username is None:
            uid, username = _feishu_login_subject(root, user_id)
        else:
            uid, username = _feishu_login_subject(root, login_username, alias_only=True)
        try:
            current = _feishu_credential(root, uid, tenant_or_app_key, login_username=username)
        except HostAPIError as exc:
            if username is not None and exc.code == "PASSWORD_NOT_CONFIGURED":
                raise _invalid_feishu_credentials() from None
            if exc.code in _FEISHU_OWNER_DENIALS:
                _verify_feishu_denial_password(
                    root, uid, username, password, allow_missing_credential=exc.status == 404 and username is None,
                )
            raise
        if not isinstance(password, str) or not _unlock_feishu_user(root, uid, password, expected=current.im_snapshot):
            raise _invalid_feishu_credentials()
    else:
        uid = _subject(account_source, user_id)
        current = _current_credential(root, account_source, uid, tenant_or_app_key)
        LocalUserLifecycle(LocalUserStore(root)).verify_user_password(uid, password)
    if _current_credential(root, account_source, uid, tenant_or_app_key) != current:
        raise HostAPIError("SESSION_REVOKED", 401)
    return _issue_session(root, current, account_source, tenant_or_app_key, ttl_seconds, totp_code=totp_code)


def _verify_feishu_denial_password(root, uid, username, password, *, allow_missing_credential):
    """已登记用户只有正确验密后才可看到当前空间状态。拒绝访问时不记录会话活跃。"""
    try:
        snapshot = _im_credential_snapshot(root, uid)
    except HostAPIError as exc:
        if allow_missing_credential and exc.code == "PASSWORD_NOT_CONFIGURED":
            return  # 保留原先无身份且无现有凭据的准确 open_id 响应。
        if exc.code == "PASSWORD_NOT_CONFIGURED":
            raise _invalid_feishu_credentials() from None
        raise
    if allow_missing_credential and not snapshot.password_hash:
        return
    if (not snapshot.password_hash or (username is not None and snapshot.login_username != username)
            or not isinstance(password, str)
            or not _unlock_feishu_user(root, uid, password, expected=snapshot, verify_only=True)):
        raise _invalid_feishu_credentials() from None


# LLM: 认证版本只进入原credential_fingerprint，无配置仍保留旧指纹口径，不增加token字段或会话账。
#   免密账号的合法表示是缺失散列；签发与验证共用同一空输入，非空散列的既有指纹逐字节不变。
# 函数用途: 让MFA启停、SSO配置和改密共同撤销旧session。
def _credential_fingerprint(root, current, *, stamp=None):
    from .totp_sso_auth import authentication_stamp
    if stamp is None:
        stamp = (authentication_stamp(root, current.owner.owner_id)
                 if current.owner.provider == 'local' and current.owner.owner_kind == 'user' else '')
    return _fingerprint((current.password_hash or '') + ('\n' + stamp if stamp else ''))


# LLM: 只供已验主因素/可信SSO调用；SSO提交时stamp必须相同，token冻结旧stamp以拒并发变更后的旧认证。
# 函数用途: 在原签发链统一消费第二因素、复核账号，再签有期限的普通用户会话。
def _issue_session(root, current, account_source, tenant_or_app_key, ttl_seconds, *, totp_code=None, expected_auth_stamp=None):
    from .totp_sso_auth import TotpSSOAuthService, authentication_stamp
    local = current.owner.provider == 'local' and current.owner.owner_kind == 'user'
    stamp = authentication_stamp(root, current.owner.owner_id) if local else ''
    if expected_auth_stamp is not None and stamp != expected_auth_stamp:
        raise HostAPIError('SESSION_REVOKED', 401)
    if local:
        TotpSSOAuthService(root).require_second_factor(current.owner.owner_id, totp_code)
        if authentication_stamp(root, current.owner.owner_id) != stamp:
            raise HostAPIError('SESSION_REVOKED', 401)
    uid = _subject(account_source, current.principal_id)
    if _current_credential(root, account_source, uid, tenant_or_app_key, allow_passwordless=True) != current:
        raise HostAPIError('SESSION_REVOKED', 401)
    issued = int(time.time())
    payload = {"schema": "user-auth-session.v1", "principal_id": current.principal_id, "account_source": account_source,
               "owner_provider": current.owner.provider, "owner_kind": current.owner.owner_kind, "owner_id": current.owner.owner_id,
               "revision": current.revision, "credential_fingerprint": _credential_fingerprint(root, current, stamp=stamp),
               "issued_at": issued, "expires_at": issued + ttl_seconds, "tenant_or_app_key": tenant_or_app_key}
    body = _encode(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
    signature = _encode(hmac.digest(_session_secret(root, create=True), body.encode("ascii"), "sha256"))
    return _session(current, account_source, issued, issued + ttl_seconds, body + "." + signature, root)


# LLM: 固定公开DTO与规范resolver产生owner_id；不把内部密码或指纹复制进结果。
# 函数用途: 为签发和验证构造同一种安全会话返回值。
def _session(current, source, issued, expires, token, root):
    open_id = current.principal_id.removeprefix(_FEISHU_PRINCIPAL_PREFIX) if source == "feishu" else None
    username = current.im_snapshot.login_username if current.im_snapshot is not None else None
    return AuthenticatedUserSession(current.principal_id, source, current.owner,
                                    resolve_owner_home(root, current.owner).owner_id, current.display_name,
                                    current.revision, issued, expires, token, open_id, username)


# LLM: HMAC先于解析身份，严格闭合载荷和类型，拒绝重复键/非有限数；失败不生成密钥或owner。
# 函数用途: 还原一个签名正确且结构合法的会话载荷。
def _token_payload(root, token):
    try:
        if type(token) is not str or not 1 <= len(token) <= 8192:
            raise ValueError("invalid token")
        body, signature = token.split(".")
        if not hmac.compare_digest(hmac.digest(_session_secret(root), body.encode("ascii"), "sha256"), _decode(signature)):
            raise ValueError("invalid signature")
        payload = json.loads(_decode(body), object_pairs_hook=unique_object, parse_constant=reject_constant)
        if type(payload) is not dict or set(payload) != _TOKEN_FIELDS or payload["schema"] != "user-auth-session.v1":
            raise ValueError("invalid payload")
        if any(type(payload[key]) is not int or payload[key] < 0 for key in ("revision", "issued_at", "expires_at")):
            raise ValueError("invalid time or revision")
        if any(type(value) is not str for key, value in payload.items() if key not in {"revision", "issued_at", "expires_at"}):
            raise ValueError("invalid identity")
        if not 0 < payload["expires_at"] - payload["issued_at"] <= 604800:
            raise ValueError("invalid lifetime")
        return payload
    except (ValueError, TypeError, UnicodeError, binascii.Error, RecursionError):
        raise HostAPIError("INVALID_SESSION", 401) from None


# LLM: 验签后现读账号/IM/MFA/SSO版本，指纹与修订均须匹配；密码less只对已验签会话开放。
# 函数用途: 验证期限及认证版本，账号禁用、改密或认证设置变化拒绝旧会话。
def verify_user_session(root: Path, session_token: str, *, now: int | None = None) -> AuthenticatedUserSession:
    root = Path(root).resolve()
    payload = _token_payload(root, session_token)
    moment = int(time.time()) if now is None else now
    if type(moment) is not int:
        raise HostAPIError("INVALID_SCHEMA")
    if moment >= payload["expires_at"]:
        raise HostAPIError("SESSION_EXPIRED", 401)
    if moment < payload["issued_at"]:
        raise HostAPIError("INVALID_SESSION", 401)
    source = payload["account_source"]
    uid = _subject(source, payload["principal_id"])
    current = _current_credential(root, source, uid, payload["tenant_or_app_key"], allow_passwordless=True)
    if (current.owner != OwnerIdentity(payload["owner_provider"], payload["owner_kind"], payload["owner_id"])
            or current.revision != payload["revision"] or current.principal_id != payload["principal_id"]
            or not hmac.compare_digest(_credential_fingerprint(root, current), payload["credential_fingerprint"])):
        raise HostAPIError("SESSION_REVOKED", 401)
    return _session(current, source, payload["issued_at"], payload["expires_at"], session_token, root)
