# LLM: 凭据表单与认证方案由宿主受控 schema 验证；字段只描述输入，不接受模型提供秘密或任意脚本。
# 模块用途: 校验私人多字段卡、有效期及 HTTP 登录/签名方案，复用原 TaskCredential 存储和网络授权。
from __future__ import annotations

import math
import re
from urllib.parse import urlsplit

_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}\Z")
_HEADER = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,63}\Z")
_FORBIDDEN_HEADERS = frozenset({"host", "content-length", "transfer-encoding", "connection", "proxy-authorization"})


ALIAS_HINT = "alias 须以小写字母或数字开头，只用小写字母、数字、点、下划线和连字符，最长 64 个字符"
EXPIRY_WARNING_HINT = "expiry_warning_seconds 须为 0 到 31536000 的整数秒，或省略使用默认值。"
TTL_HINT = "ttl_seconds 须为 0 或 60 到 {maximum} 的整数。个人长期使用请保留系统 url，设 access_scope=owner 并省略 ttl_seconds。"


class CredentialValidationError(ValueError):
    """仅供宿主公开固定的校验提示，禁止拼接参数值、路径或底层异常正文。"""


# LLM: origin 来自结构 URL，禁止内嵌密码和片段；实际出站许可继续由原 web_fetch 网络门逐跳裁决。
# 函数用途: 将接口 URL 规范为凭据允许发送的准确 origin。
def credential_origin(url, *, parameter='url'):
    # urlsplit 和 port 的异常可能带原地址或用户输入，不能直接转交工具。
    if not isinstance(url, str):
        raise CredentialValidationError(f'{parameter} 须为完整的 http 或 https 地址。')
    try:
        parts = urlsplit(url)
    except ValueError:
        raise CredentialValidationError(f'{parameter} 地址格式无效，请检查主机名和 IPv6 方括号。') from None
    if parts.scheme not in {'http','https'} or not parts.hostname:
        raise CredentialValidationError(f'{parameter} 须为包含主机名的完整 http 或 https 地址。')
    if parts.username or parts.password:
        raise CredentialValidationError(f'{parameter} 不能包含账号或密码，请只在安全卡中填写凭据。')
    if parts.fragment:
        raise CredentialValidationError(f'{parameter} 不能包含片段，请移除 # 及其后内容。')
    try:
        port = parts.port
    except ValueError:
        raise CredentialValidationError(f'{parameter} 端口无效，请填写 1 到 65535 的整数或省略端口。') from None
    return f'{parts.scheme}://{parts.hostname.lower()}:{port or (443 if parts.scheme=="https" else 80)}'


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
    if not isinstance(authentication, str):
        raise CredentialValidationError("authentication 须填写认证方式名称，仅收集时用 collected。")
    if fields is None:
        fields = ([{"name": "username", "label": "账号"}, {"name": "secret", "label": "密码"}]
                  if authentication in {"basic", "collected"} else [{"name": "secret", "label": "API Key / Token"}])
    if not isinstance(fields, list) or not 1 <= len(fields) <= 8:
        raise CredentialValidationError("fields 须包含 1 到 8 个字段，常规账号密码可省略。")
    result = []
    for index, field in enumerate(fields):
        if not isinstance(field, dict) or set(field) != {"name", "label"}:
            raise CredentialValidationError(f"fields[{index}] 须且只能声明 name 和 label。")
        name, label = field["name"], field["label"]
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise CredentialValidationError(f"fields[{index}].name 须以英文字母开头，只用字母、数字和下划线，最多 64 位。")
        if name in {"target_url", "credential_name", "credential_note"}:
            raise CredentialValidationError(f"fields[{index}].name 是卡片自带字段，请删除该项。")
        if not isinstance(label, str) or not 1 <= len(label) <= 64:
            raise CredentialValidationError(f"fields[{index}].label 须为 1 到 64 个字符的标题。")
        result.append({"name": name, "label": label})
    names = {field["name"] for field in result}
    if len(names) != len(result):
        raise CredentialValidationError("fields 中的 name 重复，请为每项指定不同名称。")
    if authentication == "basic" and names != {"username", "secret"}:
        raise CredentialValidationError("authentication=basic 时 fields 只能包含 username 和 secret，须同时提供。")
    if authentication in {"bearer", "header"} and names != {"secret"}:
        raise CredentialValidationError("authentication 为 bearer 或 header 时 fields 只能包含 secret。")
    return result


# LLM: 认证头不得重写 HTTP 目标或 framing；真实目标仍由同 origin 和原网络出口双重核验。
# 函数用途: 检查宿主认证可注入的头名。
def credential_header_name(value: object, *, parameter: str = "header_name") -> str:
    if not isinstance(value, str) or not _HEADER.fullmatch(value) or value.lower() in _FORBIDDEN_HEADERS:
        raise CredentialValidationError(f"{parameter} 不是允许的认证请求头名，请省略以用默认值，或填写 Authorization 等合法头名。")
    return value


# LLM: 只有 ready 凭据可显式允许零值，登录会话缓存仍须有限；布尔/NaN/无限不得成为期限。
# 函数用途: 规范有效秒数；allow_unlimited 时零表示持续使用，正值保留原有范围。
def credential_seconds(value: object, *, default: int, maximum: int = 31536000, allow_unlimited: bool = False) -> int:
    if value is None:
        value = default
    if allow_unlimited and type(value) is int and value == 0:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or not 60 <= value <= maximum:
        if allow_unlimited:
            raise CredentialValidationError(TTL_HINT.format(maximum=maximum))
        raise CredentialValidationError(f"auth_config.session_seconds 须为 60 到 {maximum} 的整数，省略时为 300 秒。")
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
        raise CredentialValidationError("auth_config 须为对象，未配置认证时请省略。")
    names = {field["name"] for field in fields}
    if authentication in ("basic", "bearer", "header", "collected"):
        if config:
            raise CredentialValidationError("当前 authentication 不需要额外配置，请去掉 auth_config。")
        return {}
    if authentication == "login":
        return _login_config(config, names)
    if authentication == "signature":
        return _signature_config(config, names)
    raise CredentialValidationError("authentication 须选 collected、basic、bearer、header、login 或 signature。")


# LLM: login URL 的 origin 由记录入口再次验证；令牌路径只读取 JSON 字段，不运行表达式；缺省 JSON 与旧记录字节等价。
# 函数用途: 校验 JSON/form 登录、可选 Cookie/CSRF 和有限期会话缓存。
def _login_config(config: dict, names: set[str]) -> dict:
    allowed = {
        "url",
        "body_fields",
        "preflight",
        "body_encoding",
        "token_path",
        "token_header",
        "token_prefix",
        "cookies",
        "csrf_cookie",
        "csrf_header",
        "session_seconds",
    }
    if not isinstance(config.get("url"), str):
        raise CredentialValidationError("authentication=login 需要 auth_config.url，请填写与系统 url 同源的登录地址。")
    if set(config) - allowed:
        raise CredentialValidationError("登录 auth_config 含未支持的字段，请只保留 url、body_fields 和所需的登录选项。")
    encoding = config.get("body_encoding", "json")
    if not isinstance(encoding, str) or encoding not in {"json", "form"}:
        raise CredentialValidationError("auth_config.body_encoding 登录请求体编码方式无效，仅支持 json 或 form。")
    mapping = config.get("body_fields")
    if not isinstance(mapping, dict) or not mapping or any(
        not isinstance(k, str) or not _NAME.fullmatch(k) or not isinstance(v, str) or v not in names
        for k, v in mapping.items()
    ):
        raise CredentialValidationError("auth_config.body_fields 须把登录参数名映射到 fields 中的 name，不能为空。")
    path = config.get("token_path", [])
    if not isinstance(path, list) or len(path) > 8 or any(not isinstance(v, str) or not _NAME.fullmatch(v) for v in path):
        raise CredentialValidationError("auth_config.token_path 须为字段名数组，最多 8 层。")
    cookies = config.get("cookies", False)
    if not isinstance(cookies, bool):
        raise CredentialValidationError("auth_config.cookies 须为 true 或 false。")
    if not (path or cookies):
        raise CredentialValidationError("登录须指定 auth_config.token_path 或设置 auth_config.cookies=true。")
    prefix = config.get("token_prefix", "Bearer ")
    if not isinstance(prefix, str) or len(prefix) > 32 or "\r" in prefix or "\n" in prefix:
        raise CredentialValidationError("auth_config.token_prefix 须为单行文本，最多 32 个字符。")
    csrf = config.get("csrf_cookie", "")
    if csrf and (not cookies or not isinstance(csrf, str) or not _NAME.fullmatch(csrf)):
        raise CredentialValidationError("auth_config.csrf_cookie 须为合法字段名且需要 auth_config.cookies=true。")
    result = {
        "url": config["url"],
        "body_fields": dict(mapping),
        "token_path": list(path),
        "token_header": credential_header_name(config.get("token_header", "Authorization"), parameter="auth_config.token_header"),
        "token_prefix": prefix,
        "cookies": cookies,
        "csrf_cookie": csrf,
        "csrf_header": credential_header_name(config.get("csrf_header", "X-CSRF-Token"), parameter="auth_config.csrf_header"),
        "session_seconds": credential_seconds(config.get("session_seconds"), default=300, maximum=86400),
    }
    if encoding == "form":
        result["body_encoding"] = "form"
    if "preflight" in config:
        result["preflight"] = _preflight_config(config["preflight"], mapping, config["url"])
    return result


def _preflight_config(step, mapping, login_url):
    # 登录地址由发卡和 configure 对原卡校验，预取页和 POST 必须共享该 origin。
    if not isinstance(step, dict):
        raise CredentialValidationError("auth_config.preflight 须为对象，请指定 url、body_field 和一个令牌来源。")
    origin = credential_origin(step.get("url"), parameter="auth_config.preflight.url")
    if origin != credential_origin(login_url, parameter="auth_config.url"):
        raise CredentialValidationError("auth_config.preflight.url 必须与登录地址和原卡同源，请核对协议、主机和端口。")
    target = step.get("body_field")
    if not _form_key(target) or target in mapping:
        raise CredentialValidationError("preflight.body_field 请填独立的表单字段名，不能覆盖 body_fields。")
    sources = set(step) - {"url", "body_field"}
    if len(sources) != 1 or not sources <= {"hidden_input", "header", "json_path"}:
        raise CredentialValidationError("preflight 请仅指定 hidden_input、header 或 json_path 之一。")
    source = sources.pop()
    value = step[source]
    if source == "json_path":
        if not isinstance(value, list) or not 1 <= len(value) <= 8 or not all(map(_form_key, value)):
            raise CredentialValidationError("preflight.json_path 请填 1 到 8 层的 JSON 字段名数组。")
        value = list(value)
    elif source == "header":
        if not isinstance(value, str) or not _HEADER.fullmatch(value) or value.lower() in {"cookie", "set-cookie"}:
            raise CredentialValidationError("preflight.header 请填令牌响应头名，例如 X-CSRF-Token，不能使用 Cookie。")
    elif not _form_key(value):
        raise CredentialValidationError("preflight.hidden_input 请填隐藏输入框的 name。")
    return {"url": step["url"], "body_field": target, source: value}


def _form_key(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", value) is not None


# LLM: 签名只读取准确声明的原始字段和本次 HTTP 请求事实，输出固定头；不会提供签名 oracle 给任意目标。
# 函数用途: 校验 SHA256/HMAC-SHA256 签名组成与秘密字段引用。
def _signature_config(config: dict, names: set[str]) -> dict:
    if set(config) - {"algorithm", "secret_field", "header", "parts"}:
        raise CredentialValidationError("签名 auth_config 只支持 algorithm、secret_field、header 和 parts。")
    if config.get("algorithm") not in ("hmac-sha256", "sha256"):
        raise CredentialValidationError("auth_config.algorithm 须选 hmac-sha256 或 sha256。")
    secret = config.get("secret_field", "secret")
    parts = config.get("parts")
    if not isinstance(secret, str) or secret not in names:
        raise CredentialValidationError("auth_config.secret_field 须引用 fields 中的 name。")
    if not isinstance(parts, list) or not 1 <= len(parts) <= 16:
        raise CredentialValidationError("auth_config.parts 须为包含 1 到 16 项的数组。")
    for index, part in enumerate(parts):
        if not isinstance(part, dict) or len(part) != 1:
            raise CredentialValidationError(f"auth_config.parts[{index}] 须为只含 field、literal 或 request 之一的对象。")
        kind, value = next(iter(part.items()))
        valid = isinstance(value, str) and ((kind == "field" and value in names) or (kind == "literal" and len(value) <= 128)
                 or (kind == "request" and value in {"method", "path", "body_sha256", "timestamp"}))
        if not valid:
            raise CredentialValidationError(f"auth_config.parts[{index}] 须引用表单字段、最多 128 字符的常量或受支持的请求属性。")
    return {"algorithm": config["algorithm"], "secret_field": secret,
            "header": credential_header_name(config.get("header", "X-Signature"), parameter="auth_config.header"), "parts": list(parts)}


# LLM: 收集模式只决定准确字段，不根据名称或备注猜认证协议；保留显式协议的原字段校验。
# 函数用途: 为普通账号密码或仅密码卡生成最小字段集合。
def collection_fields(authentication, fields, collection_mode):
    if collection_mode not in ("username_password", "password"):
        raise CredentialValidationError("collection_mode 须选 username_password（账号密码）或 password（仅密码）。")
    if authentication == "collected" and fields is None:
        fields = ([{"name": "username", "label": "账号"}] if collection_mode == "username_password" else []) + [{"name": "secret", "label": "密码"}]
    return credential_fields(authentication, fields)
