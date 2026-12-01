# LLM: 门户凭据只由宿主管理员经本机 CLI 签发、轮换、吊销；config/portal-credentials.json 只存原 scrypt 加盐散列和公开元数据，
#   明文令牌只在签发调用栈里出现一次并交给管理员，任何查询、响应和日志都不含明文或散列。
#   portal_id 是令牌自身的前缀，只有整枚令牌通过散列核验后才成立；请求体不能自报门户身份。
# 模块用途: 管理受信任门户的独立访问凭据，并为 /portal-auth/* 入口核验门户令牌。
from __future__ import annotations

import hmac
import re
import secrets
import threading
import time
from collections import OrderedDict
from pathlib import Path

from ..common.json_io import locked_json_path
from ..session_lock.passwords import (
    PasswordPolicyError,
    hash_password,
    validate_password_policy,
    verify_password,
)
from .admin_password import (
    CONFIG_DIR_NAME,
    AdminPasswordError,
    read_private_config_json,
    write_private_config_json,
)

PORTAL_CREDENTIALS_SCHEMA = "portal_credentials.v1"
_CREDENTIALS_FILE = "portal-credentials.json"
_PORTAL_ID = re.compile(r"[a-z0-9][a-z0-9_-]{1,31}")
# 门户密钥的随机字节数 32：与 HMAC-SHA256 密钥等长，在线猜测不可行。
PORTAL_SECRET_BYTES = 32
# 单个宿主最多登记 64 个门户凭据（条）：门户是少量受信任服务，上限防止凭据文件无界增长。
PORTAL_CREDENTIAL_MAX_ENTRIES = 64
# 进程内已验令牌缓存：键为 (portal_id, 当前登记散列, 进程随机密钥下的令牌 HMAC)，不存明文；条数沿凭据上限。
_VERIFIED_TOKEN_KEY = secrets.token_bytes(32)
_VERIFIED_TOKENS: OrderedDict[tuple[str, str, bytes], None] = OrderedDict()
_VERIFIED_TOKENS_LOCK = threading.Lock()


# LLM: code 供 CLI 与调用方分支，文案固定且不含令牌、散列或宿主路径。
# 类用途: 表示门户凭据管理或凭据文件读取失败。
class PortalCredentialError(ValueError):
    # 函数用途: 保存稳定错误码和可展示的固定说明。
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


# 函数用途: 校验管理员给出的门户编号，只允许小写字母、数字、下划线和连字符。
def validate_portal_id(value: object) -> str:
    if type(value) is not str or _PORTAL_ID.fullmatch(value) is None:
        raise PortalCredentialError(
            "PORTAL_ID_INVALID", "门户编号须为 2–32 位小写字母、数字、下划线或连字符，并以字母或数字开头。")
    return value


# 函数用途: 返回门户凭据文件位置（只由可信 home 根推导）。
def portal_credentials_path(home_root: str | Path) -> Path:
    return Path(home_root) / CONFIG_DIR_NAME / _CREDENTIALS_FILE


# LLM: 缺失返回空表；链接、坏 JSON、schema 或条目格式不符一律报错，调用方必须拒绝而不是当作无门户。
# 函数用途: 读取全部门户凭据条目。
def _read_portals(home_root: str | Path) -> dict[str, dict]:
    try:
        payload = read_private_config_json(home_root, _CREDENTIALS_FILE)
    except AdminPasswordError as exc:
        raise _store_invalid() from exc
    if payload is None:
        return {}
    portals = payload.get("portals")
    if payload.get("schema") != PORTAL_CREDENTIALS_SCHEMA or type(portals) is not dict or any(
        _PORTAL_ID.fullmatch(str(key)) is None or type(entry) is not dict or type(entry.get("secret_hash")) is not str
        or type(entry.get("revision")) is not int for key, entry in portals.items()
    ):
        raise _store_invalid()
    return portals


# 函数用途: 构造凭据文件损坏时的固定错误。
def _store_invalid() -> PortalCredentialError:
    return PortalCredentialError(
        "PORTAL_CREDENTIAL_STORE_INVALID", "门户凭据文件无法读取或格式无效，请检查宿主 config 目录后重试。")


# 函数用途: 只投影公开元数据，绝不带散列。
def _public(portal_id: str, entry: dict) -> dict[str, object]:
    return {"portal_id": portal_id, "revision": entry["revision"],
            "created_at": entry.get("created_at"), "rotated_at": entry.get("rotated_at")}


# LLM: 复用原密码策略校验；随机串偶尔缺某类字符时重新生成，不降低熵也不改策略。
# 函数用途: 生成一段满足原密码策略的高熵门户密钥。
def _new_secret() -> str:
    while True:
        secret = secrets.token_urlsafe(PORTAL_SECRET_BYTES)
        try:
            validate_password_policy(secret)
        except PasswordPolicyError:
            continue
        return secret


# LLM: 慢散列在路径锁外完成；锁内只做存在性检查与私有原子写。rotate=True 只替换既有门户，旧令牌立即失效。
# 函数用途: 签发或轮换一个门户凭据，返回只出现这一次的明文令牌及公开元数据。
def issue_portal_credential(home_root: str | Path, portal_id: object, *, rotate: bool = False) -> tuple[str, dict]:
    portal = validate_portal_id(portal_id)
    secret = _new_secret()
    digest = hash_password(secret)
    path = portal_credentials_path(home_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with locked_json_path(path):
        portals = _read_portals(home_root)
        current = portals.get(portal)
        if rotate and current is None:
            raise PortalCredentialError("PORTAL_CREDENTIAL_NOT_FOUND", "该门户尚未登记，请先用 portal-create 签发。")
        if not rotate and current is not None:
            raise PortalCredentialError("PORTAL_CREDENTIAL_EXISTS", "该门户已登记；要更换密钥请用 portal-rotate。")
        if current is None and len(portals) >= PORTAL_CREDENTIAL_MAX_ENTRIES:
            raise PortalCredentialError("PORTAL_CREDENTIAL_LIMIT_REACHED", "门户凭据已达上限，请先吊销不再使用的门户。")
        now = time.time()
        entry = {"secret_hash": digest, "revision": current["revision"] + 1 if current else 1,
                 "created_at": current.get("created_at", now) if current else now, "rotated_at": now}
        portals[portal] = entry
        write_private_config_json(home_root, _CREDENTIALS_FILE, {"schema": PORTAL_CREDENTIALS_SCHEMA, "portals": portals})
    return f"{portal}.{secret}", _public(portal, entry)


# 函数用途: 吊销一个门户凭据；返回是否确有条目被删除。
def revoke_portal_credential(home_root: str | Path, portal_id: object) -> bool:
    portal = validate_portal_id(portal_id)
    path = portal_credentials_path(home_root)
    with locked_json_path(path):
        portals = _read_portals(home_root)
        if portals.pop(portal, None) is None:
            return False
        write_private_config_json(home_root, _CREDENTIALS_FILE, {"schema": PORTAL_CREDENTIALS_SCHEMA, "portals": portals})
    return True


# 函数用途: 列出已登记门户的公开元数据，按编号排序。
def list_portal_credentials(home_root: str | Path) -> list[dict[str, object]]:
    return [_public(portal, entry) for portal, entry in sorted(_read_portals(home_root).items())]


# LLM: 令牌为 <portal_id>.<secret>；格式不符、未登记或散列不匹配都返回 None，不区分原因。凭据文件损坏时抛错由调用方失败关闭。
#   每次都重读凭据文件：吊销即删条目、轮换即换散列，缓存键含当前散列，二者都立即生效。256 位随机令牌验过一次后
#   按缓存命中放行，免去每请求一次 scrypt（约 40 ms CPU + 16 MiB）占用控制车道；缓存只存 HMAC，不存明文或散列原文以外的秘密。
# 函数用途: 核验门户令牌并返回经认证的 portal_id。
def authenticate_portal_token(home_root: str | Path, token: object) -> str | None:
    if type(token) is not str:
        return None
    portal, dot, secret = token.partition(".")
    if not dot or not secret or _PORTAL_ID.fullmatch(portal) is None:
        return None
    entry = _read_portals(home_root).get(portal)
    if entry is None:
        return None
    key = (portal, entry["secret_hash"], hmac.digest(_VERIFIED_TOKEN_KEY, secret.encode("utf-8"), "sha256"))
    with _VERIFIED_TOKENS_LOCK:
        if key in _VERIFIED_TOKENS:
            _VERIFIED_TOKENS.move_to_end(key)
            return portal
    if not verify_password(secret, entry["secret_hash"]):
        return None
    with _VERIFIED_TOKENS_LOCK:
        _VERIFIED_TOKENS[key] = None
        while len(_VERIFIED_TOKENS) > PORTAL_CREDENTIAL_MAX_ENTRIES:
            _VERIFIED_TOKENS.popitem(last=False)
    return portal


__all__ = [
    "PORTAL_CREDENTIAL_MAX_ENTRIES",
    "PORTAL_SECRET_BYTES",
    "PortalCredentialError",
    "authenticate_portal_token",
    "issue_portal_credential",
    "list_portal_credentials",
    "portal_credentials_path",
    "revoke_portal_credential",
    "validate_portal_id",
]
