"""Tier 1 飞书加解密测试:签名 fail-closed + AES-256-CBC 往返 + 篡改拒绝。"""

from __future__ import annotations

from dataclasses import replace

import pytest

from agent_py_agent.agent.adapter.feishu_crypto import (
    FeishuCryptoError,
    FeishuSignParts,
    FeishuWebhookDecodeRequest,
    compute_signature,
    decrypt_event,
    encrypt_event_for_test,
    release_webhook_replay,
    verify_and_decode_webhook,
    verify_signature,
)
from agent_py_agent.agent.adapter.feishu_replay_guard import FeishuReplayGuard


def test_signature_deterministic() -> None:
    parts = FeishuSignParts("1700000000", "nonce1", "ek-secret", b'{"a":1}')
    assert compute_signature(parts) == compute_signature(parts)
    assert len(compute_signature(parts)) == 64  # sha256 hex


def test_verify_signature_valid_invalid_and_failclosed() -> None:
    parts = FeishuSignParts("ts", "nc", "ek", b"body")
    sig = compute_signature(parts)
    assert verify_signature(parts, sig) is True
    assert verify_signature(parts, "wrong") is False
    # encrypt_key 空 → fail-closed(否则验签沦为空操作)
    assert verify_signature(FeishuSignParts("ts", "nc", "", b"body"), compute_signature(FeishuSignParts("ts", "nc", "", b"body"))) is False


def test_aes_event_roundtrip() -> None:
    key = "feishu-encrypt-key-123"
    plain = '{"type":"event","msg":"你好飞书"}'.encode()
    payload = encrypt_event_for_test(key, plain, iv=b"0123456789abcdef")
    assert decrypt_event(key, payload) == plain


def test_decrypt_wrong_key_fails_closed() -> None:
    payload = encrypt_event_for_test("right-key", b"secret", iv=b"0123456789abcdef")
    with pytest.raises(FeishuCryptoError):  # 错 key → 解出乱码 PKCS7 非法 → fail-closed
        decrypt_event("wrong-key", payload)


def test_decrypt_empty_and_malformed() -> None:
    with pytest.raises(FeishuCryptoError):
        decrypt_event("k", "")
    with pytest.raises(FeishuCryptoError):
        decrypt_event("k", "not-valid-base64!!!")


def test_encrypt_requires_16_byte_iv() -> None:
    with pytest.raises(FeishuCryptoError):
        encrypt_event_for_test("k", b"x", iv=b"short")


def test_webhook_decode_validates_v2_body_token() -> None:
    raw = b'{"schema":"2.0","header":{"token":"expected"},"event":{}}'
    assert verify_and_decode_webhook(
        FeishuWebhookDecodeRequest(raw_body=raw, verification_token="expected")
    ) == {"schema": "2.0", "header": {"token": "expected"}, "event": {}}
    assert (
        verify_and_decode_webhook(
            FeishuWebhookDecodeRequest(raw_body=raw, verification_token="wrong")
        )
        is None
    )


def _claimed_webhook(guard: FeishuReplayGuard, nonce: str = 'nonce') -> FeishuWebhookDecodeRequest:
    parts = FeishuSignParts('1000', nonce, 'key', b'{"event":{}}')
    return FeishuWebhookDecodeRequest(
        raw_body=parts.raw_body, encrypt_key=parts.encrypt_key, timestamp=parts.timestamp,
        nonce=parts.nonce, signature=compute_signature(parts), now=1000,
        replay_guard=guard, replay_claim=object(),
    )


def test_signed_webhook_retry_releases_only_the_recorded_claim() -> None:
    request = _claimed_webhook(FeishuReplayGuard())
    retry = replace(request, replay_claim=object())
    assert verify_and_decode_webhook(request) == {'event': {}}
    assert verify_and_decode_webhook(retry) is None
    assert not release_webhook_replay(retry)
    assert not release_webhook_replay(replace(request, replay_claim=None))
    assert not release_webhook_replay(replace(request, nonce='other'))
    assert not release_webhook_replay(replace(request, signature='\ud800'))
    assert not release_webhook_replay(replace(request, encrypt_key=''))
    assert release_webhook_replay(request)
    assert not release_webhook_replay(request)
    assert verify_and_decode_webhook(retry) == {'event': {}}
    assert not release_webhook_replay(request)
    assert verify_and_decode_webhook(request) is None


def test_signed_webhook_evicted_claim_cannot_release_a_new_record() -> None:
    guard = FeishuReplayGuard(max_entries=1)
    request = _claimed_webhook(guard)
    retry = replace(request, replay_claim=object())
    assert verify_and_decode_webhook(request) == {'event': {}}
    assert verify_and_decode_webhook(_claimed_webhook(guard, nonce='other')) == {'event': {}}
    assert verify_and_decode_webhook(retry) == {'event': {}}
    assert not release_webhook_replay(request)
    assert verify_and_decode_webhook(request) is None
    assert release_webhook_replay(retry)
