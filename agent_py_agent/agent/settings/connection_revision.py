"""在同进程比较已冻结的模型连接版本。"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets

_SALT = secrets.token_bytes(32)


# LLM: 进程随机盐的 HMAC 只供版本对比；缓存不保存 api_key、自定义头或完整连接。
# 函数用途: 对原连接快照生成不可直接反查凭据的进程内版本摘要。
def connection_revision(config: dict) -> str:
    raw = json.dumps(config, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()
    return hmac.new(_SALT, raw, hashlib.sha256).hexdigest()
