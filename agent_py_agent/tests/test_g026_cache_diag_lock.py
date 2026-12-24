"""026 回归测试：热缓存下 cache_diagnostics 全局锁获取次数为 O(1)，且对外诊断字段逐字节不变。"""
from __future__ import annotations

import json
import threading
from collections import OrderedDict

import pytest

from agent_py_agent.agent.backends import cache_diagnostics as cd

# 热缓存下第二次请求允许的最大 _CACHE_LOCK 获取次数（整次请求至多批量读一次、无新项时不写或至多写一次）。
MAX_WARM_LOCK_ACQUISITIONS = 2

EXPECTED_SURFACE_5_JSON = (
    '{"chain_checkpoints":['
    '{"chain":"ed95ec545261f8835febf3fc9ed00e04131a2889a1b7ee89b92e504aef7e5803","index":3},'
    '{"chain":"613f3bfb241914374908f19ad5386cc63826d25612af12bcd1694867631fef4e","index":5}],'
    '"content_chain_checkpoints":['
    '{"chain":"ed95ec545261f8835febf3fc9ed00e04131a2889a1b7ee89b92e504aef7e5803","index":3},'
    '{"chain":"d8d96d05ce54d1ac2f986aaa46514af6e8422fd7dd4e9bd4202ddcaa545d52c5","index":5}],'
    '"content_chain_schema":"message_cache_control_excluded.v1",'
    '"endpoint":"73eadd229ee3e2854a0959f90b236f7d79ee639c8226cea4cb6af49ab0bd0c5c",'
    '"message_count":5,'
    '"model":"8359fc674504e2d401a01159007def2792c58366500c8779435e2f81fc3068e3",'
    '"options":"53f63f4ad2f192740540f684dfc1c9a1d0b269e7292ff64af30ef7c880fab1ea",'
    '"partial":false,'
    '"partition_options":{"thinking":"5720a18d00467d6f1a641630f9ce8a08478920e198c403fca1f5452bf982f91e"},'
    '"schema":"request_surface.v3",'
    '"system":"08485dfec7d998266ac29cbf626d8f9cd95ad81db25d5a3a0e567770071f13d5",'
    '"system_components":{"system_prompt":"0123456789abcdef","tool_catalog":"fedcba9876543210"},'
    '"system_text_digest":"602a85016e44e0799eecea114ad6cda4909d42e7547dd806dc1478dc60ebbc7f",'
    '"tool_count":2,'
    '"tool_names_digest":"2759fae27746c91c9daf08ecb7c99151839e6ba5a16e4bcdeabc2b903993b26a",'
    '"tool_names_schema":"tool_names.v2",'
    '"tools":"b1cadb3e4b690884dc5c3bb364903ce6b7424d21763680d5b545befa2295020b"}'
)

EXPECTED_SURFACE_200_JSON = (
    '{"chain_checkpoints":['
    '{"chain":"c465c0e0789aff6e8e6ab7b81845e679bcd61bbfc4d8f1bb275cd90f3cf087d0","index":32},'
    '{"chain":"4683025021d7ef199537bc4a21f7c4221ab880a678e1090802dd01c2c9bd4c73","index":64},'
    '{"chain":"389bc16dec16ca42b65163cafa30af771ddb3c738d244c6cf6587f31c8a1d190","index":96},'
    '{"chain":"5034fd292c33f5c98a45713e40ade70c9aa8d158518bf3fa0848a12460882338","index":128},'
    '{"chain":"c6053ede84cac979d23dc764e3e4697eac568cbfdfc6b4a9c2a7dc88a0e743aa","index":160},'
    '{"chain":"8f7431b83c04fcc9c2cee2367c0d191cb47136ed14646371d1962ad0edfe2af3","index":192},'
    '{"chain":"b2d3fab0746056a42bc7dbb866840988b5427622f9c3483ca2a887ef17bb0552","index":198},'
    '{"chain":"8d4461bdd18ac6c69d5dcb66070b32468a2f4f99bab11b6f8836fb21fa294b2b","index":200}],'
    '"content_chain_checkpoints":['
    '{"chain":"c465c0e0789aff6e8e6ab7b81845e679bcd61bbfc4d8f1bb275cd90f3cf087d0","index":32},'
    '{"chain":"4683025021d7ef199537bc4a21f7c4221ab880a678e1090802dd01c2c9bd4c73","index":64},'
    '{"chain":"389bc16dec16ca42b65163cafa30af771ddb3c738d244c6cf6587f31c8a1d190","index":96},'
    '{"chain":"5034fd292c33f5c98a45713e40ade70c9aa8d158518bf3fa0848a12460882338","index":128},'
    '{"chain":"c6053ede84cac979d23dc764e3e4697eac568cbfdfc6b4a9c2a7dc88a0e743aa","index":160},'
    '{"chain":"8f7431b83c04fcc9c2cee2367c0d191cb47136ed14646371d1962ad0edfe2af3","index":192},'
    '{"chain":"b2d3fab0746056a42bc7dbb866840988b5427622f9c3483ca2a887ef17bb0552","index":198},'
    '{"chain":"9cb1e7f0f1f42400bec4b27c029628680eb0a5f292d43e156bc9ce86ce72b7b7","index":200}],'
    '"content_chain_schema":"message_cache_control_excluded.v1",'
    '"endpoint":"73eadd229ee3e2854a0959f90b236f7d79ee639c8226cea4cb6af49ab0bd0c5c",'
    '"message_count":200,'
    '"model":"8359fc674504e2d401a01159007def2792c58366500c8779435e2f81fc3068e3",'
    '"options":"53f63f4ad2f192740540f684dfc1c9a1d0b269e7292ff64af30ef7c880fab1ea",'
    '"partial":false,'
    '"partition_options":{"thinking":"5720a18d00467d6f1a641630f9ce8a08478920e198c403fca1f5452bf982f91e"},'
    '"schema":"request_surface.v3",'
    '"system":"08485dfec7d998266ac29cbf626d8f9cd95ad81db25d5a3a0e567770071f13d5",'
    '"system_components":{"system_prompt":"0123456789abcdef","tool_catalog":"fedcba9876543210"},'
    '"system_text_digest":"602a85016e44e0799eecea114ad6cda4909d42e7547dd806dc1478dc60ebbc7f",'
    '"tool_count":2,'
    '"tool_names_digest":"2759fae27746c91c9daf08ecb7c99151839e6ba5a16e4bcdeabc2b903993b26a",'
    '"tool_names_schema":"tool_names.v2",'
    '"tools":"b1cadb3e4b690884dc5c3bb364903ce6b7424d21763680d5b545befa2295020b"}'
)

EXPECTED_COMPARE_198_TO_200_JSON = (
    '{"baseline_available":true,'
    '"cache_control_only_prefix_changed":true,'
    '"cache_control_only_system_changed":false,'
    '"changed_block_index":198,'
    '"changes":["history_prefix_changed"],'
    '"comparable":true,'
    '"content_prefix_changed":false,'
    '"content_prefix_comparable":true,'
    '"content_shared_message_prefix":198,'
    '"current_tool_count":2,'
    '"current_tool_names_digest":"2759fae27746c91c9daf08ecb7c99151839e6ba5a16e4bcdeabc2b903993b26a",'
    '"partial":false,'
    '"request_surface_version":"v3",'
    '"server_cache_state":"unknown",'
    '"shared_message_prefix":192,'
    '"system_component_changes":[],'
    '"system_components_comparable":true,'
    '"tool_names_comparable":true}'
)

EXPECTED_PUBLIC_198_TO_200_JSON = (
    '{"baseline_available":true,'
    '"cache_control_only_prefix_changed":true,'
    '"changed_block_index":198,'
    '"changes":["history_prefix_changed"],'
    '"comparable":true,'
    '"content_prefix_changed":false,'
    '"content_prefix_comparable":true,'
    '"content_shared_message_prefix":198,'
    '"current_tool_count":2,'
    '"current_tool_names_digest":"2759fae27746c91c9daf08ecb7c99151839e6ba5a16e4bcdeabc2b903993b26a",'
    '"partial":false,'
    '"request_surface_version":"v3",'
    '"server_cache_state":"unknown",'
    '"shared_message_prefix":192,'
    '"system_component_changes":[],'
    '"system_components_comparable":true,'
    '"tool_names_comparable":true}'
)


class _CountingLock:
    """保持与 threading.Lock() 相同语义，仅记录成功获取次数。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.acquisitions = 0

    def __enter__(self) -> bool:
        self._lock.acquire()
        self.acquisitions += 1
        return True

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self._lock.release()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        ok = self._lock.acquire(blocking) if timeout < 0 else self._lock.acquire(blocking, timeout)
        if ok:
            self.acquisitions += 1
        return ok

    def release(self) -> None:
        self._lock.release()

    def locked(self) -> bool:
        return self._lock.locked()


def _make_plain_payload(message_count: int) -> dict[str, object]:
    return {
        "model": "claude-sonnet-4-5",
        "system": "system-prefix",
        "messages": [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"turn-{i}"}
            for i in range(message_count)
        ],
        "tools": [{"name": "read_file", "input_schema": {"type": "object"}}],
        "stream": True,
    }


def _make_rich_payload(message_count: int) -> dict[str, object]:
    messages = []
    for i in range(message_count):
        role = "user" if i % 2 == 0 else "assistant"
        block: dict[str, object] = {"type": "text", "text": f"msg-{i}-payload"}
        if i == message_count - 1:
            block["cache_control"] = {"type": "ephemeral"}
        messages.append({"role": role, "content": [block]})
    return {
        "model": "claude-sonnet-4-5",
        "system": [{"type": "text", "text": "system-prefix", "cache_control": {"type": "ephemeral"}}],
        "messages": messages,
        "tools": [
            {"name": "read_file", "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}}},
            {"name": "write_file", "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}}},
        ],
        "thinking": {"type": "enabled", "budget_tokens": 2048},
        "temperature": 0.0,
        "stream": True,
    }


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


@pytest.fixture
def isolated_cache(monkeypatch: pytest.MonkeyPatch) -> _CountingLock:
    lock = _CountingLock()
    monkeypatch.setattr(cd, "_CACHE_LOCK", lock)
    monkeypatch.setattr(cd, "_ROW_DIGEST_CACHE", OrderedDict(), raising=False)
    monkeypatch.setattr(cd, "_CHAIN_STEP_CACHE", OrderedDict(), raising=False)
    monkeypatch.setattr(cd, "_ROW_CACHE_BYTES", 0, raising=False)
    return lock


def test_g026_second_request_lock_acquisitions_do_not_grow_with_message_count(
    isolated_cache: _CountingLock,
) -> None:
    endpoint = "https://api.example.invalid/v1/messages"

    payload_5 = _make_plain_payload(5)
    cd.request_surface(payload_5, endpoint)
    isolated_cache.acquisitions = 0
    cd.request_surface(payload_5, endpoint)
    warm_5 = isolated_cache.acquisitions

    payload_200 = _make_plain_payload(200)
    cd.request_surface(payload_200, endpoint)
    isolated_cache.acquisitions = 0
    cd.request_surface(payload_200, endpoint)
    warm_200 = isolated_cache.acquisitions

    assert warm_200 == warm_5 and warm_200 <= MAX_WARM_LOCK_ACQUISITIONS, (
        f"热缓存第二次请求 _CACHE_LOCK 获取次数随消息条数增长或超上限："
        f"warm_5={warm_5}, warm_200={warm_200}, max={MAX_WARM_LOCK_ACQUISITIONS}"
    )


def test_g026_diagnostics_output_byte_identical_to_pre_fix(
    isolated_cache: _CountingLock,
) -> None:
    del isolated_cache
    endpoint = "https://api.example.invalid/v1/messages"
    components = [("system_prompt", "0123456789abcdef"), ("tool_catalog", "fedcba9876543210")]

    surface_5_cold = cd.request_surface(
        _make_rich_payload(5),
        endpoint,
        extra_checkpoint_positions=(3,),
        system_components=components,
    )
    surface_5_warm = cd.request_surface(
        _make_rich_payload(5),
        endpoint,
        extra_checkpoint_positions=(3,),
        system_components=components,
    )
    assert _canonical_bytes(surface_5_cold) == EXPECTED_SURFACE_5_JSON.encode("utf-8")
    assert _canonical_bytes(surface_5_warm) == EXPECTED_SURFACE_5_JSON.encode("utf-8")

    surface_198 = cd.request_surface(
        _make_rich_payload(198),
        endpoint,
        system_components=components,
    )
    surface_200_cold = cd.request_surface(
        _make_rich_payload(200),
        endpoint,
        extra_checkpoint_positions=(198,),
        system_components=components,
    )
    surface_200_warm = cd.request_surface(
        _make_rich_payload(200),
        endpoint,
        extra_checkpoint_positions=(198,),
        system_components=components,
    )
    assert _canonical_bytes(surface_200_cold) == EXPECTED_SURFACE_200_JSON.encode("utf-8")
    assert _canonical_bytes(surface_200_warm) == EXPECTED_SURFACE_200_JSON.encode("utf-8")

    compared = cd.compare_request_surfaces(surface_198, surface_200_warm)
    public = cd.public_cache_diagnostic(compared)
    assert _canonical_bytes(compared) == EXPECTED_COMPARE_198_TO_200_JSON.encode("utf-8")
    assert _canonical_bytes(public) == EXPECTED_PUBLIC_198_TO_200_JSON.encode("utf-8")
