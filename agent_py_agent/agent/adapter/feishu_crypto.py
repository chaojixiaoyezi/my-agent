"""飞书 webhook 加解密(Tier 1 飞书接入,移植 参考实现 im/feishu_crypto.py)。

my-agent 现有 feishu.py 只验签、**缺加密事件解密**(配了 Encrypt Key 时飞书发的是 AES 加密体);
本模块补上。研究确认 参考实现 是三家里唯一真实现飞书 AES 解密 + fail-closed 的。

- 签名:``sha256(timestamp + nonce + encrypt_key + raw_body)``,常数时间比较;**encrypt_key 空则
  fail-closed**(签名不含任何秘密,攻击者可自算匹配 → 验签沦为空操作)。
- 加密事件:``AES-256-CBC``,key = ``SHA256(encrypt_key)``(32 字节),IV = 密文前 16 字节,PKCS7(块 16)。

自建取舍:签名/结构解析/PKCS7 全 stdlib 自建;**AES 唯一借库**(stdlib 无 AES、密码学不能手搓),
用 Phase 1 已引的可选 cryptography,缺失则明确报错(不静默)。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass
from typing import NamedTuple

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    _HAS_CRYPTO = True
except ImportError:
    _HAS_CRYPTO = False


class FeishuCryptoError(Exception):
    pass


class FeishuSignParts(NamedTuple):
    """飞书签名的四个分量(打包传参,内聚 + 满足参数数纪律)。"""

    timestamp: str
    nonce: str
    encrypt_key: str
    raw_body: bytes


@dataclass(frozen=True)
class FeishuWebhookDecodeRequest:
    raw_body: bytes
    encrypt_key: str = ""
    verification_token: str = ""
    timestamp: str = ""
    nonce: str = ""
    signature: str = ""
    timestamp_tolerance_seconds: int = 300
    now: float | None = None
    replay_guard: object | None = None
    defer_replay_commit: bool = False
    allow_known_replay: bool = False
    replay_claim: object | None = None


def compute_signature(parts: FeishuSignParts) -> str:
    content = parts.timestamp.encode() + parts.nonce.encode() + parts.encrypt_key.encode() + parts.raw_body
    return hashlib.sha256(content).hexdigest()


def verify_signature(parts: FeishuSignParts, signature: str) -> bool:
    if not (parts.timestamp and parts.nonce and signature and parts.encrypt_key):
        return False  # encrypt_key 空 → fail-closed
    return hmac.compare_digest(compute_signature(parts), signature)


# LLM: 只记录固定诊断码；不得泄露签名、nonce、密钥和原始事件。
# 函数用途: 记录安全拒绝原因并返回False。
def _reject_webhook(code: str) -> None:
    import logging

    logging.getLogger(__name__).warning('%s', code, extra={'diagnostic_code': code})


# LLM: 仅在验签成功后调用；None guard保持旧的无缓存行为，生产入口显式传入实例级guard。
# 函数用途: 校验签名事件的闭区间时间窗，并原子防止窗口内重放。
def _signed_replay_is_fresh(request: FeishuWebhookDecodeRequest, *, record: bool) -> bool | None:
    import math
    import time

    from .feishu_replay_guard import FeishuReplayClockRollbackError, FeishuReplayGuard

    tolerance = request.timestamp_tolerance_seconds
    if type(tolerance) is not int or tolerance < 0:
        return _reject_webhook('FEISHU_TIMESTAMP_INVALID')
    try:
        timestamp = int(request.timestamp)
        now = float(time.time() if request.now is None else request.now)
    except (TypeError, ValueError, OverflowError):
        return _reject_webhook('FEISHU_TIMESTAMP_INVALID')
    if not math.isfinite(now):
        return _reject_webhook('FEISHU_TIMESTAMP_INVALID')
    try:
        outside = abs(now - timestamp) > tolerance
    except OverflowError:
        outside = True
    if outside:
        return _reject_webhook('FEISHU_TIMESTAMP_OUT_OF_WINDOW')
    if request.replay_guard is None:
        return True
    if not isinstance(request.replay_guard, FeishuReplayGuard):
        return _reject_webhook('FEISHU_REPLAY_GUARD_INVALID')
    try:
        accepted = request.replay_guard.check_and_record(request.timestamp, request.nonce,
            request.signature, now=now, valid_until=timestamp + tolerance, record=record,
            claim=request.replay_claim)
    except FeishuReplayClockRollbackError:
        return _reject_webhook('FEISHU_CLOCK_ROLLBACK')
    except (TypeError, ValueError, OverflowError):
        return _reject_webhook('FEISHU_REPLAY_GUARD_INVALID')
    return accepted


def _signed_request_fresh(request: FeishuWebhookDecodeRequest, *, record: bool, allow_committed: bool = False) -> bool:
    fresh = _signed_replay_is_fresh(request, record=record)
    if fresh is False and not allow_committed:
        _reject_webhook('FEISHU_REPLAY_DETECTED')
    return fresh is True or (fresh is False and allow_committed)


def _signature_matches(request: FeishuWebhookDecodeRequest) -> bool:
    return verify_signature(
        FeishuSignParts(request.timestamp, request.nonce, request.encrypt_key, request.raw_body),
        request.signature,
    )


def commit_webhook_replay(request: FeishuWebhookDecodeRequest) -> bool:
    """认证后的事件持久受理才提交签名回执，拒绝或限流时保留重试机会。"""
    if not request.encrypt_key:
        return bool(request.verification_token)
    return _signature_matches(request) and _signed_request_fresh(request, record=True)


def is_committed_webhook_replay(request: FeishuWebhookDecodeRequest) -> bool | None:
    """已提交为 True，未提交为 False，签名或时间权威失效时为 None。"""
    if not request.encrypt_key:
        return False
    if not _signature_matches(request):
        return None
    fresh = _signed_replay_is_fresh(request, record=False)
    return None if fresh is None else not fresh


def release_webhook_replay(request: FeishuWebhookDecodeRequest) -> bool:
    """供验签成功且确定未派发的调用方释放自己持有的回放记录。"""
    from .feishu_replay_guard import FeishuReplayGuard

    if not request.encrypt_key or not isinstance(request.replay_guard, FeishuReplayGuard):
        return False
    return request.replay_guard.release(request.timestamp, request.nonce, request.signature,
                                        claim=request.replay_claim)


# LLM: 单参公共入口兼容旧调用；token-only没有签名时间戳，防重放沿已有event_id准入而非伪造时间窗。
# 函数用途: 统一验签、时效、防重放和解密，任一步失败即拒绝。
def verify_and_decode_webhook(request: FeishuWebhookDecodeRequest) -> dict | None:
    """飞书 webhook 的唯一验真/解密入口；任一步失败都返回 None。"""
    if not request.encrypt_key and not request.verification_token:
        return None
    if request.encrypt_key and (
        not _signature_matches(request) or not _signed_request_fresh(
            request, record=False, allow_committed=request.defer_replay_commit and request.allow_known_replay)
    ):
        return None
    try:
        outer = json.loads(request.raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(outer, dict):
        return None
    if not request.encrypt_key and not _verification_token_matches(
        outer,
        request.verification_token,
    ):
        return None
    inner = outer
    if "encrypt" in outer:
        if not request.encrypt_key:
            return None
        try:
            inner = json.loads(decrypt_event(request.encrypt_key, str(outer["encrypt"])))
        except Exception:
            return None
    if not isinstance(inner, dict):
        return None
    if request.encrypt_key and not request.defer_replay_commit and not _signed_request_fresh(request, record=True):
        return None
    return inner


def _verification_token_matches(payload: dict, expected: str) -> bool:
    header = payload.get("header") if isinstance(payload.get("header"), dict) else {}
    actual = str(payload.get("token") or header.get("token") or "")
    return bool(expected) and hmac.compare_digest(actual, expected)


def _require_crypto() -> None:
    if not _HAS_CRYPTO:
        raise FeishuCryptoError("飞书加密事件需 AES-256-CBC,请装 cryptography(stdlib 无 AES,不能自建)")


def _pkcs7_unpad16(padded: bytes) -> bytes:
    pad_len = padded[-1] if padded else 0
    if pad_len < 1 or pad_len > 16 or pad_len > len(padded):
        raise FeishuCryptoError("PKCS7 填充非法")
    return padded[:-pad_len]


def decrypt_event(encrypt_key: str, encrypted_b64: str) -> bytes:
    """解密飞书 ``encrypt`` 载荷;任何一步出错都 fail-closed。"""
    _require_crypto()
    if not encrypted_b64:
        raise FeishuCryptoError("空的加密载荷")
    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    try:
        raw = base64.b64decode(encrypted_b64)
    except (ValueError, TypeError) as exc:
        raise FeishuCryptoError("base64 解码失败") from exc
    if len(raw) <= 16 or (len(raw) - 16) % 16 != 0:
        raise FeishuCryptoError("密文长度非法")
    iv, ciphertext = raw[:16], raw[16:]
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    return _pkcs7_unpad16(padded)


def encrypt_event_for_test(encrypt_key: str, plaintext: bytes, iv: bytes) -> str:
    """测试助手:产出飞书格式加密载荷(iv + 密文,base64);非生产用。"""
    _require_crypto()
    if len(iv) != 16:
        raise FeishuCryptoError("IV 必须为 16 字节")
    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    pad_len = 16 - (len(plaintext) % 16)
    padded = plaintext + bytes([pad_len]) * pad_len
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    return base64.b64encode(iv + ciphertext).decode("ascii")
