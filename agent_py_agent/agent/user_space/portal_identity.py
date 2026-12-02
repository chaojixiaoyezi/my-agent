# LLM: 只读身份核验：管理员→本地账号→飞书登录账号名依次认领用户名，复用原验密、失败节流、停用、管理员绑定与第二因素检查，
#   不另建密码账或会话。结果只含公开主体事实；pwd_fp 是宿主会话密钥下对原凭据指纹的 HMAC 截断值，不是散列本身，
#   改密、启停第二因素都会让它变化。飞书核验走 verify_only，不刷新私聊活跃时间，只登记原失败节流。
#   新来源（LDAP/OIDC 等）只需实现同样的 owns/verify/current 三个方法并登记到 PORTAL_IDENTITY_PROVIDERS。
# 模块用途: 为受信任门户提供统一的密码核验、会话复核与就绪查询，并写入有界的脱敏审计账。
from __future__ import annotations

import hmac
import sqlite3
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

from ..common.json_io import append_private_jsonl_capped, locked_json_path
from ..plugin_host.errors import HostAPIError
from ..session_lock.passwords import verify_password
from ..session_lock.service import UnlockService
from ..session_lock.store import SessionLockStore
from . import user_auth
from .admin_password import (
    ADMIN_PASSWORD_FAILURE_WINDOW_SECONDS,
    ADMIN_PASSWORD_LOCK_SECONDS,
    ADMIN_PASSWORD_MAX_FAILURES_COUNT,
    CONFIG_DIR_NAME,
    AdminPasswordError,
    admin_password_revision,
    admin_password_status,
    read_private_config_json,
    verify_admin_password,
    write_private_config_json,
)
from .local_user_store import LocalUserStore
from .owner_resolver import resolve_owner_home
from .totp_sso_auth import TotpSSOAuthService, authentication_stamp

ADMIN_USERNAME = "admin"
# 门户认证审计账每段最多保留 5000 条：按原分段轮转，账本总量有界。
PORTAL_AUTH_AUDIT_MAX_ENTRIES = 5000
# pwd_fp 取 HMAC-SHA256 十六进制前 32 个字符：128 位足以识别改密，又不公开完整摘要。
PORTAL_PWD_FP_HEX_CHARS = 32
_AUDIT_PARTS = ("data", "portal-auth", "audit.jsonl")
_PWD_FP_LABEL = "portal-auth.pwd_fp.v1"
_AUDIT_TARGET_LABEL = "portal-auth.audit-target.v1"
_LOCAL_ATTEMPTS_FILE = "portal-local-user-attempts.json"
_LOCAL_ATTEMPTS_SCHEMA = "portal_local_user_attempts.v1"
_FEISHU_STATE_DENIALS = frozenset({
    "USER_DISABLED", "USER_NOT_FOUND", "IDENTITY_NOT_FOUND", "MANAGED_USER_WEB_ONLY_CHANNEL_RESTRICTED",
    "ADMIN_OWNER_FORBIDDEN",
})
_MESSAGES = {
    "INVALID_CREDENTIALS": (401, "用户名或密码不正确。请核对后重试；飞书用户请使用在飞书私聊设置的登录账号名与解锁密码。"),
    "ACCOUNT_DISABLED": (403, "账号已停用或不可登录。请联系管理员核对账号状态。"),
    "AUTH_LOCKED_OUT": (429, "密码尝试次数过多，账号暂时锁定。请在 retry_after_seconds 秒后重试。"),
    "ADMIN_CHANNEL_BOUND_FORBIDDEN": (
        403, "该飞书账号已绑定为管理员，不能以普通飞书账号登录门户。请使用 admin 账号和管理员密码登录。"),
    "PRINCIPAL_NOT_FOUND": (404, "账号不存在或登录名已变更。请让用户重新登录。"),
    "PASSWORD_CHANGED": (401, "账号凭据已变化。请让用户重新登录。"),
    "PORTAL_AUTH_UNAVAILABLE": (503, "宿主身份存储暂不可读，本次未完成核验。请稍后重试或联系管理员检查存储。"),
    "TOTP_REQUIRED": (401, "该账号已启用两步验证。请在 totp_code 字段提交验证器中的当前动态码后重试。"),
    "TOTP_INVALID": (401, "动态码不正确或已使用。请提交验证器中最新的动态码后重试。"),
    "TOTP_RATE_LIMITED": (429, "动态码错误次数过多，已暂时限制。请在 retry_after_seconds 秒后重试。"),
}
# 原认证链的错误码 → 门户合同错误码（第二因素码沿原码、补可行动文案）；其余已登记码（如 IDENTITY_AMBIGUOUS）原样透出。
_HOST_CODES = {
    "INVALID_CREDENTIALS": "INVALID_CREDENTIALS", "PASSWORD_NOT_CONFIGURED": "INVALID_CREDENTIALS",
    "USER_NOT_FOUND": "PRINCIPAL_NOT_FOUND", "IDENTITY_NOT_FOUND": "PRINCIPAL_NOT_FOUND",
    "USER_DISABLED": "ACCOUNT_DISABLED", "MANAGED_USER_WEB_ONLY_CHANNEL_RESTRICTED": "ACCOUNT_DISABLED",
    "ADMIN_OWNER_FORBIDDEN": "ADMIN_CHANNEL_BOUND_FORBIDDEN", "STORE_UNAVAILABLE": "PORTAL_AUTH_UNAVAILABLE",
    "INVALID_SESSION": "PASSWORD_CHANGED", "TOTP_REQUIRED": "TOTP_REQUIRED", "TOTP_INVALID": "TOTP_INVALID",
    "TOTP_RATE_LIMITED": "TOTP_RATE_LIMITED",
}
# 复核时这些结论表示“会话已失效”（200 active=false），其余错误仍按 HTTP 错误返回。
_INACTIVE_REASONS = {
    "INVALID_CREDENTIALS": "PRINCIPAL_NOT_FOUND", "PRINCIPAL_NOT_FOUND": "PRINCIPAL_NOT_FOUND",
    "ACCOUNT_DISABLED": "ACCOUNT_DISABLED", "AUTH_LOCKED_OUT": "AUTH_LOCKED_OUT",
    "ADMIN_CHANNEL_BOUND_FORBIDDEN": "ADMIN_CHANNEL_BOUND_FORBIDDEN", "PASSWORD_CHANGED": "PASSWORD_CHANGED",
}


# LLM: message 为固定可展示文案；retry_after_seconds 只在锁定时出现，不透露密码对错以外的账号事实。
# 类用途: 携带门户接口的结构化错误码、HTTP 状态和剩余锁定秒数。
class PortalAuthError(Exception):
    # 函数用途: 保存错误码、状态、文案及可选重试秒数。
    def __init__(self, code: str, status: int, message: str, *, retry_after_seconds: int | None = None) -> None:
        super().__init__(message)
        self.code, self.status, self.message = code, status, message
        self.retry_after_seconds = retry_after_seconds

    # 函数用途: 生成不含秘密的错误响应正文。
    def body(self) -> dict[str, object]:
        body: dict[str, object] = {"ok": False, "error_code": self.code, "message": self.message}
        if self.retry_after_seconds is not None:
            body["retry_after_seconds"] = self.retry_after_seconds
        return body


# 函数用途: 按登记文案构造门户错误。
def portal_error(code: str, *, retry_after_seconds: float | None = None) -> PortalAuthError:
    status, message = _MESSAGES[code]
    seconds = None if retry_after_seconds is None else max(1, int(retry_after_seconds + 0.999))
    return PortalAuthError(code, status, message, retry_after_seconds=seconds)


# 函数用途: 把原认证链错误转换为门户合同错误，未映射的已登记码原样透出。
def _from_host_error(error: HostAPIError) -> PortalAuthError:
    code = _HOST_CODES.get(error.code)
    return portal_error(code) if code is not None else PortalAuthError(error.code, error.status, error.message)


# LLM: 字段集合即对外合同；不含散列、盐、令牌或宿主路径。
# 类用途: 门户可见的公开主体事实。
@dataclass(frozen=True)
class PortalPrincipal:
    username: str
    display_name: str
    role: str
    owner_id: str
    auth_source: str
    status: str
    revision: int
    pwd_fp: str
    can_write: bool
    read_only: bool
    in_audit_group: bool

    # 函数用途: 返回响应用的普通字典。
    def to_dict(self) -> dict[str, object]:
        return asdict(self)


# LLM: 密钥沿原 local_users/.auth_session_secret（只在成功验密后创建）；标签做域分离，与会话签名互不混用。
# 函数用途: 计算凭据指纹的带密钥不可逆摘要。
def _pwd_fp(root: Path, source: str, principal_id: str, material: str, *, create_key: bool) -> str:
    try:
        key = user_auth._session_secret(root, create=create_key)
    except HostAPIError as error:
        raise _from_host_error(error) from None
    message = "\n".join((_PWD_FP_LABEL, source, principal_id, material)).encode("utf-8")
    return hmac.new(key, message, "sha256").hexdigest()[:PORTAL_PWD_FP_HEX_CHARS]


# LLM: 本地账号门户验密的失败节流，阈值、窗口与锁定时长沿管理员密码常量（10 分钟内错 5 次锁 10 分钟），按
#   portal-auth:<portal_id>:<账号> 分账（与管理员按门户分账同口径）。账只在文件锁内读改写，scrypt 验密在锁外，
#   并发猜测至多多出并发数次。outcome=None 只读剩余锁定秒数，True 清零，False 记一次失败；过期条目顺带清理。
#   账内只有时间戳，不含密码或散列；文件损坏或不可写时失败关闭（503），不放行。
# 函数用途: 读取或更新本地账号门户验密失败节流账，返回锁定剩余秒数。
def _local_user_attempt(root: Path, key: str, outcome: bool | None) -> float:
    path = root / CONFIG_DIR_NAME / _LOCAL_ATTEMPTS_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with locked_json_path(path):
            moment = time.time()
            payload = read_private_config_json(root, _LOCAL_ATTEMPTS_FILE) or {}
            ledger = payload.get("attempts") or {}
            if type(ledger) is not dict:
                raise ValueError("portal attempts ledger")
            locked_until = float((ledger.get(key) or {}).get("locked_until") or 0.0)
            if outcome is None or locked_until > moment:
                return max(0.0, locked_until - moment)
            if outcome:
                if ledger.pop(key, None) is None:
                    return 0.0
            else:
                failures = [value for value in (ledger.get(key) or {}).get("failures") or ()
                            if moment - ADMIN_PASSWORD_FAILURE_WINDOW_SECONDS < float(value) <= moment]
                failures.append(moment)
                ledger[key] = ({"failures": [], "locked_until": moment + ADMIN_PASSWORD_LOCK_SECONDS}
                               if len(failures) >= ADMIN_PASSWORD_MAX_FAILURES_COUNT
                               else {"failures": failures, "locked_until": 0.0})
            live = {name: entry for name, entry in ledger.items()
                    if float(entry.get("locked_until") or 0.0) > moment
                    or any(moment - ADMIN_PASSWORD_FAILURE_WINDOW_SECONDS < float(value)
                           for value in entry.get("failures") or ())}
            write_private_config_json(root, _LOCAL_ATTEMPTS_FILE,
                                      {"schema": _LOCAL_ATTEMPTS_SCHEMA, "attempts": live})
            return max(0.0, float((live.get(key) or {}).get("locked_until") or 0.0) - moment)
    except (AdminPasswordError, OSError, ValueError, TypeError, AttributeError):
        raise portal_error("PORTAL_AUTH_UNAVAILABLE") from None


# LLM: owns 只判断用户名归属（不验密）；verify 验密并返回主体；current 不验密、只按现存事实重建主体供复核。
# 类用途: 门户身份来源的最小接口，供后续 LDAP/OIDC 等来源接入。
class PortalIdentityProvider(Protocol):
    source: str

    # 函数用途: 判断该来源是否认领此用户名。
    def owns(self, root: Path, username: str) -> bool: ...

    # 函数用途: 验证密码并返回主体。
    def verify(self, root: Path, username: str, password: str, *, portal_id: str,
               totp_code: str | None) -> PortalPrincipal: ...

    # 函数用途: 不验密地重建当前主体。
    def current(self, root: Path, username: str, *, create_key: bool) -> PortalPrincipal: ...


# LLM: 用户名固定 admin；失败节流按门户分账（attempt_key=portal-auth:<portal_id>），与 IM /admin 的计数互不牵连。
# 类用途: 管理员来源，密码沿 config/admin-password.json 原服务核验。
class AdminProvider:
    source = "admin"

    # 函数用途: 只认领固定管理员用户名。
    def owns(self, root: Path, username: str) -> bool:
        return username == ADMIN_USERNAME

    # LLM: 验密前后各读一次密码记录修订；中间被改密则拒绝（PASSWORD_CHANGED），主体只由验密所用的那份修订构造，
    #   不会给旧密码的登录签出新凭据的 pwd_fp。
    # 函数用途: 校验管理员密码，锁定期内返回剩余秒数。
    def verify(self, root: Path, username: str, password: str, *, portal_id: str,
               totp_code: str | None) -> PortalPrincipal:
        try:
            before = admin_password_revision(root)
            check = verify_admin_password(root, password, attempt_key=f"portal-auth:{portal_id}")
            after = admin_password_revision(root) if check.ok else before
        except (AdminPasswordError, OSError, ValueError):
            raise portal_error("PORTAL_AUTH_UNAVAILABLE") from None
        if not check.ok:
            if check.retry_after_seconds > 0:
                raise portal_error("AUTH_LOCKED_OUT", retry_after_seconds=check.retry_after_seconds)
            raise portal_error("INVALID_CREDENTIALS")
        if after != before or after == "missing":
            raise portal_error("PASSWORD_CHANGED")
        return self._principal(root, after, create_key=True)

    # 函数用途: 按当前管理员密码记录重建主体；未设置密码视为不存在。
    def current(self, root: Path, username: str, *, create_key: bool) -> PortalPrincipal:
        if username != ADMIN_USERNAME:
            raise portal_error("PRINCIPAL_NOT_FOUND")
        try:
            material = admin_password_revision(root)
        except AdminPasswordError:
            raise portal_error("PORTAL_AUTH_UNAVAILABLE") from None
        if material == "missing":
            raise portal_error("PRINCIPAL_NOT_FOUND")
        return self._principal(root, material, create_key=create_key)

    # 函数用途: 由一份密码记录修订构造管理员主体。
    def _principal(self, root: Path, material: str, *, create_key: bool) -> PortalPrincipal:
        return PortalPrincipal(ADMIN_USERNAME, ADMIN_USERNAME, "admin", "local/main", self.source, "active", 1,
                               _pwd_fp(root, self.source, "local/main", material, create_key=create_key),
                               can_write=True, read_only=False, in_audit_group=True)


# LLM: 先查门户失败节流、再验密，验对后才做停用/owner 检查与第二因素（与飞书分支一致：账号状态只在密码正确后公开）；
#   主体由验密时的同一份账号记录与凭据构造，验证期间被改密、改认证设置或改记录即拒绝。审计组成员即 auditor，只读。
# 类用途: 受管本地账号来源（local_users/<uid>.json）。
class LocalUserProvider:
    source = "local_user"

    # 函数用途: 已登记的本地账号编号才归本来源。
    def owns(self, root: Path, username: str) -> bool:
        try:
            return LocalUserStore(root).read_user(username) is not None
        except HostAPIError as error:
            if error.code == "INVALID_SCHEMA":
                return False
            raise _from_host_error(error) from None

    # 函数用途: 校验本地账号密码与已启用的第二因素，失败按门户与账号节流。
    def verify(self, root: Path, username: str, password: str, *, portal_id: str,
               totp_code: str | None) -> PortalPrincipal:
        key = f"portal-auth:{portal_id}:{username}"
        remaining = _local_user_attempt(root, key, None)
        if remaining > 0:
            raise portal_error("AUTH_LOCKED_OUT", retry_after_seconds=remaining)
        try:
            user = LocalUserStore(root).read_user(username)
        except HostAPIError as error:
            raise _from_host_error(error) from None
        if (user is None or not user.password_hash or not isinstance(password, str)
                or not verify_password(password, user.password_hash)):
            remaining = _local_user_attempt(root, key, False)
            if remaining > 0:
                raise portal_error("AUTH_LOCKED_OUT", retry_after_seconds=remaining)
            raise portal_error("INVALID_CREDENTIALS")
        # scrypt 在账本锁外跑：期间并发失败已触发锁定时，成功登记读到剩余锁定即拒绝，不签出主体。
        remaining = _local_user_attempt(root, key, True)
        if remaining > 0:
            raise portal_error("AUTH_LOCKED_OUT", retry_after_seconds=remaining)
        try:
            credential = user_auth._current_credential(root, "local", username, "")
            stamp = authentication_stamp(root, username)
            if credential.revision != user.revision or credential.password_hash != user.password_hash:
                raise portal_error("PASSWORD_CHANGED")
            TotpSSOAuthService(root).require_second_factor(username, totp_code)
            if (authentication_stamp(root, username) != stamp
                    or user_auth._current_credential(root, "local", username, "") != credential):
                raise portal_error("PASSWORD_CHANGED")
        except HostAPIError as error:
            if error.code == "TOTP_RATE_LIMITED":
                raise portal_error("TOTP_RATE_LIMITED", retry_after_seconds=self._totp_remaining(root, username)) from None
            raise _from_host_error(error) from None
        return self._principal(root, username, credential, user, stamp, create_key=True)

    # 函数用途: 按当前账号记录重建主体，停用或缺失时报错；账号记录与凭据须是同一修订。
    def current(self, root: Path, username: str, *, create_key: bool) -> PortalPrincipal:
        try:
            user = LocalUserStore(root).read_user(username)
            credential = user_auth._current_credential(root, "local", username, "")
            stamp = authentication_stamp(root, username)
        except HostAPIError as error:
            raise _from_host_error(error) from None
        if user is None:
            raise portal_error("PRINCIPAL_NOT_FOUND")
        if credential.revision != user.revision:
            raise portal_error("PASSWORD_CHANGED")
        return self._principal(root, username, credential, user, stamp, create_key=create_key)

    # 函数用途: 读取第二因素限速剩余秒数；读不到时按 1 秒给出，仍保持 429。
    @staticmethod
    def _totp_remaining(root: Path, username: str) -> float:
        try:
            return TotpSSOAuthService(root).rate_limit_remaining(username)
        except HostAPIError:
            return 1.0

    # 函数用途: 由同一份账号记录、凭据与认证戳构造本地账号主体。
    def _principal(self, root: Path, username: str, credential, user, stamp: str, *,
                   create_key: bool) -> PortalPrincipal:
        auditor = user.in_audit_group is True
        material = user_auth._credential_fingerprint(root, credential, stamp=stamp)
        return PortalPrincipal(username, credential.display_name or username, "auditor" if auditor else "user",
                               resolve_owner_home(root, credential.owner).owner_id, self.source, "active",
                               credential.revision,
                               _pwd_fp(root, self.source, credential.principal_id, material, create_key=create_key),
                               can_write=not auditor, read_only=auditor, in_audit_group=auditor)


# LLM: 只按飞书登录账号名认领（alias_only），与原 Web 登录共用 #200 私聊锁库的凭据、失败退避与停用/管理员绑定检查；
#   账号状态类拒绝须先验对密码才公开，错误密码统一 INVALID_CREDENTIALS。
# 类用途: 飞书门户登录账号来源。
class FeishuPortalProvider:
    source = "feishu_portal"

    # 函数用途: 作为最后一个来源认领其余用户名，未知账号名由核验统一拒绝。
    def owns(self, root: Path, username: str) -> bool:
        return True

    # LLM: 慢验密只复核 IM 密码、登录名与用户名修订；验密期间仍可能新增管理员绑定、停用 owner/账号或身份绑定换代。
    #   验密成功后经同一权威读口（_feishu_credential，与 Web 发证复核同源）重读有效凭据：读口拒绝时按其码公开（密码已
    #   验对），重读结果与验密前不是同一份时按合同返回 PASSWORD_CHANGED；成功主体只由复核确认过的快照构造。
    # 函数用途: 用原私聊锁库核验飞书解锁密码，不刷新私聊活跃时间。
    def verify(self, root: Path, username: str, password: str, *, portal_id: str,
               totp_code: str | None) -> PortalPrincipal:
        uid, alias = self._subject(root, username)
        try:
            try:
                credential = user_auth._feishu_credential(root, uid, "", login_username=alias)
            except HostAPIError as error:
                if error.code in _FEISHU_STATE_DENIALS:
                    user_auth._verify_feishu_denial_password(root, uid, alias, password, allow_missing_credential=False)
                raise
            if not user_auth._unlock_feishu_user(root, uid, password, expected=credential.im_snapshot, verify_only=True):
                raise HostAPIError("INVALID_CREDENTIALS", 401)
            confirmed = user_auth._feishu_credential(root, uid, "", login_username=alias)
        except HostAPIError as error:
            raise self._error(root, uid, error) from None
        if confirmed != credential:
            raise portal_error("PASSWORD_CHANGED")
        return self._principal(root, alias, confirmed, create_key=True)

    # 函数用途: 不验密地按当前凭据、绑定与失败退避状态重建主体。
    def current(self, root: Path, username: str, *, create_key: bool) -> PortalPrincipal:
        uid, alias = self._subject(root, username)
        try:
            credential = user_auth._feishu_credential(root, uid, "", login_username=alias)
        except HostAPIError as error:
            raise self._error(root, uid, error) from None
        return self._principal(root, alias, credential, create_key=create_key)

    # 函数用途: 把登录账号名解析为准确 open_id 与规范账号名。
    @staticmethod
    def _subject(root: Path, username: str) -> tuple[str, str]:
        try:
            uid, alias = user_auth._feishu_login_subject(root, username, alias_only=True)
        except HostAPIError as error:
            raise _from_host_error(error) from None
        return uid, alias

    # LLM: 锁定窗口沿原 UnlockService 读取；本次失败触发锁定时同样返回剩余秒数。
    # 函数用途: 转换飞书分支错误，锁定时附剩余秒数。
    @staticmethod
    def _error(root: Path, uid: str, error: HostAPIError) -> PortalAuthError:
        if error.code in {"ACCOUNT_LOCKED", "INVALID_CREDENTIALS"}:
            with user_auth._SERVICE_LOCK:
                try:
                    remaining = UnlockService(SessionLockStore.open_existing(root)).lockout_remaining(uid)
                except (OSError, sqlite3.Error):
                    remaining = 0.0
            if remaining > 0:
                return portal_error("AUTH_LOCKED_OUT", retry_after_seconds=remaining)
        return _from_host_error(error)

    # LLM: 飞书凭据修订是 63 位整数，超过 JSON 数在 JS/TS 与 Go any 里的安全整数（2^53）会被舍入，复核即误判
    #   REVISION_CHANGED；门户可见修订只取低 53 位（核验与复核同一投影），Web 会话令牌里的原修订不变。
    # 函数用途: 由同一凭据快照构造飞书主体。
    def _principal(self, root: Path, alias: str, credential, *, create_key: bool) -> PortalPrincipal:
        material = user_auth._credential_fingerprint(root, credential)
        return PortalPrincipal(alias, credential.display_name, "user",
                               resolve_owner_home(root, credential.owner).owner_id, self.source, "active",
                               credential.revision % (1 << 53),
                               _pwd_fp(root, self.source, credential.principal_id, material, create_key=create_key),
                               can_write=True, read_only=False, in_audit_group=False)


# 认领顺序即核验顺序：管理员、本地账号、飞书登录账号名。
PORTAL_IDENTITY_PROVIDERS: tuple[PortalIdentityProvider, ...] = (AdminProvider(), LocalUserProvider(), FeishuPortalProvider())
PORTAL_AUTH_SOURCES = tuple(provider.source for provider in PORTAL_IDENTITY_PROVIDERS)


# 函数用途: 依次交给认领该用户名的来源验密，返回公开主体。
def verify_portal_password(home_root: str | Path, username: str, password: str, *, portal_id: str,
                           totp_code: str | None = None) -> PortalPrincipal:
    root = Path(home_root).resolve()
    for provider in PORTAL_IDENTITY_PROVIDERS:
        if provider.owns(root, username):
            return provider.verify(root, username, password, portal_id=portal_id, totp_code=totp_code)
    raise portal_error("INVALID_CREDENTIALS")


# LLM: 先比 pwd_fp（改密最具体），再比 owner 与修订；失效时不返回新的主体，门户必须让用户重新验密。
# 函数用途: 按现存事实复核门户会话是否仍有效。
def introspect_portal_session(home_root: str | Path, claim: dict) -> dict[str, object]:
    root = Path(home_root).resolve()
    provider = next(item for item in PORTAL_IDENTITY_PROVIDERS if item.source == claim["auth_source"])
    try:
        principal = provider.current(root, claim["username"], create_key=False)
    except PortalAuthError as error:
        reason = _INACTIVE_REASONS.get(error.code)
        if reason is None:
            raise
        return {"active": False, "reason_code": reason, "principal": None}
    if not hmac.compare_digest(principal.pwd_fp, claim["pwd_fp"]):
        reason = "PASSWORD_CHANGED"
    elif principal.owner_id != claim["owner_id"] or principal.revision != claim["revision"]:
        reason = "REVISION_CHANGED"
    else:
        return {"active": True, "reason_code": "ACTIVE", "principal": principal.to_dict()}
    return {"active": False, "reason_code": reason, "principal": None}


# LLM: initialized=管理员密码已设置；multi_user=已有本地账号或飞书私聊锁库。只读，不创建任何文件。
# 函数用途: 返回门户身份接口的就绪状态。
def portal_auth_status(home_root: str | Path) -> dict[str, object]:
    root = Path(home_root).resolve()
    try:
        users = LocalUserStore(root).list_user_ids()
    except HostAPIError as error:
        raise _from_host_error(error) from None
    return {"initialized": admin_password_status(root).get("configured") is True,
            "multi_user": bool(users) or (root / "session_lock" / "private_chat_locks.db").is_file(),
            "supported_sources": list(PORTAL_AUTH_SOURCES)}


# LLM: 用户名能被某来源解析为现存账号时原样记录；解析不到的输入（可能是误填进用户名框的密码）不写原文，只记宿主
#   会话密钥下的截断 HMAC 供关联，密钥尚未生成时两者都留空。只读，不创建文件、不计失败。
# 函数用途: 返回审计账可记录的目标用户名或其带密钥摘要。
def portal_audit_target(home_root: str | Path, username: str) -> tuple[str | None, str | None]:
    root = Path(home_root).resolve()
    try:
        if username == ADMIN_USERNAME or LocalUserProvider().owns(root, username):
            return username, None
        return user_auth._feishu_login_subject(root, username, alias_only=True)[1], None
    except (HostAPIError, PortalAuthError, OSError, ValueError, sqlite3.Error):
        pass
    try:
        key = user_auth._session_secret(root, create=False)
    except (HostAPIError, OSError, ValueError):
        return None, None
    message = "\n".join((_AUDIT_TARGET_LABEL, username)).encode("utf-8")
    return None, hmac.new(key, message, "sha256").hexdigest()[:PORTAL_PWD_FP_HEX_CHARS]


# LLM: 记录只含门户、来源 IP、目标用户名（或未解析输入的带密钥摘要）、来源与结果码；密码、散列、令牌一律不入账。
#   分段有界轮转，0600 私有。
# 函数用途: 追加一条门户认证审计记录。
def record_portal_auth_event(home_root: str | Path, record: dict[str, object]) -> None:
    entry = {"at": round(time.time(), 3), **record}
    append_private_jsonl_capped(Path(home_root).joinpath(*_AUDIT_PARTS), entry,
                                max_records=PORTAL_AUTH_AUDIT_MAX_ENTRIES, segmented=True)


# 函数用途: 返回审计账位置（供运维与测试读取）。
def portal_auth_audit_path(home_root: str | Path) -> Path:
    return Path(home_root).joinpath(*_AUDIT_PARTS)


__all__ = [
    "ADMIN_USERNAME",
    "PORTAL_AUTH_AUDIT_MAX_ENTRIES",
    "PORTAL_AUTH_SOURCES",
    "PORTAL_IDENTITY_PROVIDERS",
    "PORTAL_PWD_FP_HEX_CHARS",
    "PortalAuthError",
    "PortalIdentityProvider",
    "PortalPrincipal",
    "introspect_portal_session",
    "portal_audit_target",
    "portal_auth_audit_path",
    "portal_auth_status",
    "portal_error",
    "record_portal_auth_event",
    "verify_portal_password",
]
