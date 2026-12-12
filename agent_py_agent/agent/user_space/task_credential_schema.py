# LLM: 凭据表单与认证方案由宿主受控 schema 验证；字段只描述输入，不接受模型提供秘密或任意脚本。
# 模块用途: 校验私人多字段卡、有效期及 HTTP 登录/签名方案，复用原 TaskCredential 存储和网络授权。
from __future__ import annotations

import math
import re

_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}\Z")
_HEADER = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,63}\Z")
_FORBIDDEN_HEADERS = frozenset({"host", "content-length", "transfer-encoding", "connection", "proxy-authorization"})


def credential_secret_fields(names: set[str], auth_config: object) -> frozenset[str]:
    """请求和后续配置都已校验字段引用。仅未被选作密钥的普通账号可单独留存。"""
    if not isinstance(auth_config, dict):
        return frozenset(names)
    # Basic、Bearer 和自定义头固定使用 secret，签名可指定任意声明字段。
    selected = auth_config.get('secret_field')
    return frozenset(name for name in names if name != 'username' or name == selected)


# LLM: 字段标识是准确映射，不用 label/自然语言推断用途；一到八字段均按秘密处理。
# 函数用途: 标准认证生成默认表单，其它方式必须提供明确字段；所有值只由私人卡回调取得。
def credential_fields(authentication: str, fields: object = None) -> list[dict[str, str]]:
    if fields is None:
        fields = ([{"name": "username", "label": "账号"}, {"name": "secret", "label": "密码"}]
                  if authentication in {"basic", "collected"} else [{"name": "secret", "label": "API Key / Token"}])
    if not isinstance(fields, list) or not 1 <= len(fields) <= 8:
        raise ValueError("凭据表单需要一到八个字段")
    result = []
    for field in fields:
        if not isinstance(field, dict) or set(field) != {"name", "label"}:
            raise ValueError("凭据字段只能声明 name 和 label")
        name, label = field["name"], field["label"]
        if not isinstance(name, str) or not _NAME.fullmatch(name) or name in {"target_url", "credential_name", "credential_note"} or not isinstance(label, str) or not 1 <= len(label) <= 64:
            raise ValueError("凭据字段名称无效")
        result.append({"name": name, "label": label})
    names = {field["name"] for field in result}
    required = {"username", "secret"} if authentication in {"basic", "collected"} else {"secret"}
    if len(names) != len(result) or (authentication in {"basic", "bearer", "header"} and names != required):
        raise ValueError("凭据字段重复或与认证方式不符")
    return result


# LLM: 认证头不得重写 HTTP 目标或 framing；真实目标仍由同 origin 和原网络出口双重核验。
# 函数用途: 检查宿主认证可注入的头名。
def credential_header_name(value: object) -> str:
    if not isinstance(value, str) or not _HEADER.fullmatch(value) or value.lower() in _FORBIDDEN_HEADERS:
        raise ValueError("认证请求头无效")
    return value


# LLM: 只有 ready 凭据可显式允许零值，登录会话缓存仍须有限；布尔/NaN/无限不得成为期限。
# 函数用途: 规范有效秒数；allow_unlimited 时零表示持续使用，正值保留原有范围。
def credential_seconds(value: object, *, default: int, maximum: int = 31536000, allow_unlimited: bool = False) -> int:
    if value is None:
        value = default
    if allow_unlimited and type(value) is int and value == 0:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or not 60 <= value <= maximum:
        raise ValueError("有效期必须是 60 秒到一年之间的整数")
    return value


# LLM: 只认原记录明确的 ttl=0/deadline=0；缺失、布尔或损坏记录仍失败关闭，不迁移旧有限期限。
# 函数用途: 给使用、状态和登录缓存提交共用一个 ready 期限判定，不读取秘密或改账。
def credential_ready_expired(row: dict, *, now: float) -> bool:
    deadline = row.get('ready_expires_at')
    if type(deadline) not in {int, float}:
        return True
    try:
        if not math.isfinite(deadline) or deadline < 0:
            return True
    except OverflowError:
        return True
    if deadline == 0:
        return type(row.get('ttl_seconds')) is not int or row['ttl_seconds'] != 0
    return now >= deadline


# LLM: 登录和签名只允许声明式映射；没有 eval、shell、任意代码或不受控目标，参数不含秘密值。
# 函数用途: 验证认证方案并返回可持久化的规范副本。
def credential_auth_config(authentication: str, value: object, fields: list[dict[str, str]]) -> dict:
    config = {} if value is None else value
    if not isinstance(config, dict):
        raise ValueError("认证方案必须是对象")
    names = {field["name"] for field in fields}
    if authentication in {"basic", "bearer", "header", "collected"}:
        if config:
            raise ValueError("此认证方式不需要额外方案")
        return {}
    if authentication == "login":
        return _login_config(config, names)
    if authentication == "signature":
        return _signature_config(config, names)
    raise ValueError("认证方式无效")


# LLM: login URL 的 origin 由记录入口再次验证；令牌路径只读取 JSON 字段，不运行表达式；缺省 JSON 与旧记录字节等价。
# 函数用途: 校验 JSON/form 登录、可选 Cookie/CSRF 和有限期会话缓存。
def _login_config(config: dict, names: set[str]) -> dict:
    allowed = {
        "url",
        "body_fields",
        "body_encoding",
        "token_path",
        "token_header",
        "token_prefix",
        "cookies",
        "csrf_cookie",
        "csrf_header",
        "session_seconds",
    }
    if set(config) - allowed or not isinstance(config.get("url"), str):
        raise ValueError("登录方案字段无效")
    encoding = config.get("body_encoding", "json")
    if not isinstance(encoding, str) or encoding not in {"json", "form"}:
        raise ValueError("登录请求体编码方式无效，仅支持 json 或 form")
    mapping = config.get("body_fields")
    if not isinstance(mapping, dict) or not mapping or any(not isinstance(k, str) or not _NAME.fullmatch(k) or v not in names for k, v in mapping.items()):
        raise ValueError("登录字段必须引用表单字段")
    path = config.get("token_path", [])
    if not isinstance(path, list) or len(path) > 8 or any(not isinstance(v, str) or not _NAME.fullmatch(v) for v in path):
        raise ValueError("令牌路径无效")
    cookies = config.get("cookies", False)
    if not isinstance(cookies, bool) or not (path or cookies):
        raise ValueError("登录必须声明令牌或 Cookie")
    prefix = config.get("token_prefix", "Bearer ")
    if not isinstance(prefix, str) or len(prefix) > 32 or "\r" in prefix or "\n" in prefix:
        raise ValueError("令牌前缀无效")
    csrf = config.get("csrf_cookie", "")
    if csrf and (not cookies or not isinstance(csrf, str) or not _NAME.fullmatch(csrf)):
        raise ValueError("CSRF Cookie 无效")
    result = {
        "url": config["url"],
        "body_fields": dict(mapping),
        "token_path": list(path),
        "token_header": credential_header_name(config.get("token_header", "Authorization")),
        "token_prefix": prefix,
        "cookies": cookies,
        "csrf_cookie": csrf,
        "csrf_header": credential_header_name(config.get("csrf_header", "X-CSRF-Token")),
        "session_seconds": credential_seconds(config.get("session_seconds"), default=300, maximum=86400),
    }
    if encoding == "form":
        result["body_encoding"] = "form"
    return result


# LLM: 签名只读取准确声明的原始字段和本次 HTTP 请求事实，输出固定头；不会提供签名 oracle 给任意目标。
# 函数用途: 校验 SHA256/HMAC-SHA256 签名组成与秘密字段引用。
def _signature_config(config: dict, names: set[str]) -> dict:
    if set(config) - {"algorithm", "secret_field", "header", "parts"} or config.get("algorithm") not in {"hmac-sha256", "sha256"}:
        raise ValueError("签名算法无效")
    secret = config.get("secret_field", "secret")
    parts = config.get("parts")
    if secret not in names or not isinstance(parts, list) or not 1 <= len(parts) <= 16:
        raise ValueError("签名字段无效")
    for part in parts:
        if not isinstance(part, dict) or len(part) != 1:
            raise ValueError("签名组成无效")
        kind, value = next(iter(part.items()))
        valid = ((kind == "field" and value in names) or (kind == "literal" and isinstance(value, str) and len(value) <= 128)
                 or (kind == "request" and value in {"method", "path", "body_sha256", "timestamp"}))
        if not valid:
            raise ValueError("签名组成无效")
    return {"algorithm": config["algorithm"], "secret_field": secret,
            "header": credential_header_name(config.get("header", "X-Signature")), "parts": list(parts)}


# LLM: 收集模式只决定准确字段，不根据名称或备注猜认证协议；保留显式协议的原字段校验。
# 函数用途: 为普通账号密码或仅密码卡生成最小字段集合。
def collection_fields(authentication, fields, collection_mode):
    if collection_mode not in {"username_password", "password"}:
        raise ValueError("凭据收集字段模式无效")
    if authentication == "collected" and fields is None:
        fields = ([{"name": "username", "label": "账号"}] if collection_mode == "username_password" else []) + [{"name": "secret", "label": "密码"}]
    return credential_fields(authentication, fields)
