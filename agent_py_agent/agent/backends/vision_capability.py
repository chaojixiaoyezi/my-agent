# LLM: 视觉能力事实的唯一来源模块。事实只由结构化结果决定：正确颜色的 tool_use → supported；供应商对图片块的 typed 拒绝
#   （ProviderRequestRejectedError）→ unsupported；答错/不调用工具 → inconclusive（有界重试、不缓存）；工具能力探针未证明原生
#   工具 → unavailable（不缓存）；网络/额度/认证错误（ProviderRecoverableError/ProviderConfigurationError）原样上抛、不缓存；
#   出站协议合同在本地拦下的请求（ProviderRequestShapeInvalidError）没有发到服务端，按 unavailable、不缓存，不能记成拒收图片。
#   缓存按脱敏线路与凭据代次进程内共享，确定事实有 TTL 和字节预算，在途锁只随参与线程存活。
#   不落盘、不读模型自述、不按模型名猜。
# 模块用途: 判断当前模型到底能不能看图，供含图历史压缩决定走归档引用还是随图摘要。
from __future__ import annotations

import base64
import hashlib
import secrets
import struct
import threading
import time
import zlib
from collections import OrderedDict
from dataclasses import dataclass

from ..common.fast_dataclass import fast_frozen
from ..concurrency.interrupt import wait_interruptibly
from ..tooling.runtime_contracts import ToolChoice
from .base import ProviderRequestOptions
from .errors import (
    ProviderConfigurationError,
    ProviderRecoverableError,
    ProviderRequestRejectedError,
    ProviderRequestShapeInvalidError,
)
from .http import _capability_probe_key, _CapabilityValidity, _probe_revocation_generation

VISION_SUPPORTED = "supported"
VISION_UNSUPPORTED = "unsupported"
VISION_INCONCLUSIVE = "inconclusive"
VISION_UNAVAILABLE = "unavailable"

# 探针用的四种纯色；模型必须用结构化工具参数回答其中一个，文字回答不算。
_PROBE_COLORS = {"red": (255, 0, 0), "green": (0, 160, 0), "blue": (0, 0, 255), "yellow": (255, 220, 0)}
_PROBE_TOOL_NAME = "my_agent_vision_probe"
# 看图探测最多试 2 次：一次失败可能是偶发，再多会拖慢探测；证据以成功回包为准。
_PROBE_MAX_ATTEMPT_COUNT = 2
_PROBE_TOOL = {
    "name": _PROBE_TOOL_NAME,
    "description": "Internal vision capability probe with no host-side effect. Report the dominant color of the attached image.",
    "input_schema": {
        "type": "object",
        "properties": {"color": {"type": "string", "enum": sorted(_PROBE_COLORS)}},
        "required": ["color"],
        "additionalProperties": False,
    },
}
_PROBE_PROMPT = (
    "Internal vision capability probe. Look at the attached 8x8 image and call "
    f"{_PROBE_TOOL_NAME} exactly once with its dominant color. Do not answer in prose."
)


# LLM: status 是机器判定字段；fact_source 直接进压缩 checkpoint 的 media_fact_source；evidence 只作日志/展示。
# 类用途: 一次视觉能力判定的结构化结果。
@fast_frozen
@dataclass(frozen=True, slots=True)
class VisionCapability:
    status: str
    fact_source: str
    evidence: str = ""

    @property
    def supported(self) -> bool:
        return self.status == VISION_SUPPORTED


# 视觉能力探测结果用于缓存命中的有效时间。
_CACHE_TTL_SECONDS = 300
# 视觉能力缓存允许保留的估算字节总量。
_CACHE_MAX_BYTES = 64 * 1024
# 容器、摘要、代次和对象的固定摊销保证短值也受数目上界约束。
_CACHE_ENTRY_OVERHEAD = 1024
_CACHE_LOCK = threading.Lock()
# 视觉能力缓存已计入预算的字节数初值。
_CACHE_BYTES = 0
# 视觉能力缓存的初始代次，用于区分失效前后发起的查询。
_CACHE_EPOCH = 0
_CacheKey = tuple[bytes, int, _CapabilityValidity]
_CACHE: OrderedDict[_CacheKey, tuple[float, int, VisionCapability]] = OrderedDict()
_KEY_LOCKS: dict[_CacheKey, threading.Lock] = {}
_KEY_USERS: dict[_CacheKey, int] = {}


# 函数用途: 生成一张 8×8 纯色 PNG 的字节（进程内构造，不落盘），供探针请求携带。
def probe_png_bytes(color: str) -> bytes:
    rgb = bytes(_PROBE_COLORS[color])
    raw = b"".join(b"\x00" + rgb * 8 for _ in range(8))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", 8, 8, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")


def vision_capability_cache_key(backend: object) -> _CacheKey:
    # 复用工具探针的完整身份与撤销代次；目录只保留摘要，端点也可能带查询凭据。
    route = _capability_probe_key(backend)
    generation, credential = _probe_revocation_generation(route[-1])
    model = getattr(backend, "model", "") or ""
    api_base = getattr(backend, "api_base", "") or ""
    digest = hashlib.sha256(repr((route, model, api_base)).encode("utf-8", "surrogatepass")).digest()
    return digest, generation, credential


def _cached_capability_locked(key: _CacheKey) -> VisionCapability | None:
    global _CACHE_BYTES
    entry = _CACHE.get(key)
    if entry is None:
        return None
    if entry[0] <= time.monotonic():
        del _CACHE[key]
        _CACHE_BYTES -= entry[1]
        return None
    _CACHE.move_to_end(key)
    return entry[2]


def _cache_capability_locked(key: _CacheKey, result: VisionCapability) -> None:
    global _CACHE_BYTES
    size = _CACHE_ENTRY_OVERHEAD + 4 * (len(result.status) + len(result.fact_source) + len(result.evidence))
    if size > _CACHE_MAX_BYTES:
        return
    previous = _CACHE.pop(key, None)
    if previous is not None:
        _CACHE_BYTES -= previous[1]
    while _CACHE_BYTES + size > _CACHE_MAX_BYTES:
        _, (_, old_size, _) = _CACHE.popitem(last=False)
        _CACHE_BYTES -= old_size
    _CACHE[key] = (time.monotonic() + _CACHE_TTL_SECONDS, size, result)
    _CACHE_BYTES += size


def resolve_vision_capability(backend: object) -> VisionCapability:
    """返回当前配置代的视觉证据，等待同键探针时保持可取消。"""
    key = vision_capability_cache_key(backend)
    with _CACHE_LOCK:
        cached = _cached_capability_locked(key)
        if cached is not None:
            return cached
        lock = _KEY_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _KEY_LOCKS[key] = lock
        _KEY_USERS[key] = _KEY_USERS.get(key, 0) + 1
    acquired = False
    try:
        while not (acquired := lock.acquire(blocking=False)):
            wait_interruptibly(0.05)
        wait_interruptibly(0)
        if vision_capability_cache_key(backend) != key:
            return VisionCapability(VISION_UNAVAILABLE, "probe_unavailable", "probe_configuration_changed")
        with _CACHE_LOCK:
            epoch = _CACHE_EPOCH
            cached = _cached_capability_locked(key)
            if cached is not None:
                return cached
        result = probe_vision_capability(backend)
        if vision_capability_cache_key(backend) != key:
            return VisionCapability(VISION_UNAVAILABLE, "probe_unavailable", "probe_configuration_changed")
        if result.status in (VISION_SUPPORTED, VISION_UNSUPPORTED):
            with _CACHE_LOCK:
                if epoch == _CACHE_EPOCH:
                    _cache_capability_locked(key, result)
        return result
    finally:
        if acquired:
            lock.release()
        with _CACHE_LOCK:
            # 等待中的调用也持引用；先释放实际锁，再撤销登记。
            remaining = _KEY_USERS[key] - 1
            if remaining:
                _KEY_USERS[key] = remaining
            else:
                del _KEY_USERS[key]
                del _KEY_LOCKS[key]


def reset_vision_capability_cache() -> None:
    global _CACHE_BYTES, _CACHE_EPOCH
    with _CACHE_LOCK:
        _CACHE.clear()
        _CACHE_BYTES = 0
        _CACHE_EPOCH += 1
        # 同键当前持锁者和等待者继续串行；旧探针不得把事实写回已清空的缓存。


# LLM: 探针依赖原生工具调用，先要求 probe_tool_capability().native_supported；发一次请求（图 + 固定说明 + 单工具），
#   只认与真实颜色一致的 tool_use 为 supported。异常分类见模块头；本函数不缓存，缓存由 resolve_vision_capability 负责。
#   支持 typed options 的后端显式收到 is_probe；旧后端不传新关键字，空输出仍由本探针判不确定，不执行工具。
# 函数用途: 对一个后端实例执行一次真实的视觉能力探针。
def probe_vision_capability(backend: object) -> VisionCapability:
    tool_probe = getattr(backend, "probe_tool_capability", None)
    if not callable(tool_probe):
        return VisionCapability(VISION_UNAVAILABLE, "probe_unavailable", "no_tool_capability_probe")
    if not bool(getattr(tool_probe(), "native_supported", False)):
        return VisionCapability(VISION_UNAVAILABLE, "probe_unavailable", "native_tools_unsupported")
    evidence = "probe_no_attempt"
    for attempt in range(1, _PROBE_MAX_ATTEMPT_COUNT + 1):
        color = secrets.choice(sorted(_PROBE_COLORS))
        image = {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                             "data": base64.b64encode(probe_png_bytes(color)).decode("ascii")}}
        message = {"role": "user", "content": [{"type": "text", "text": _PROBE_PROMPT}, image]}
        try:
            response = backend.generate(
                _PROBE_PROMPT, tools=[dict(_PROBE_TOOL)], tool_choice=ToolChoice.auto("vision_capability_probe"),
                messages=[message],
                **({"request_options": ProviderRequestOptions(is_probe=True)}
                   if getattr(backend, "supports_provider_request_options", False) else {}),
            )
        except ProviderRequestShapeInvalidError as exc:
            return VisionCapability(VISION_UNAVAILABLE, "probe_unavailable", f"request_shape_invalid:{exc.details.get('rule', '')}")
        except ProviderRequestRejectedError as exc:
            code = str(getattr(exc, "error_code", "") or "").strip().upper()[:96]
            return VisionCapability(VISION_UNSUPPORTED, "probe_unsupported", f"provider_rejected_media{':' + code if code else ''}")
        except (InterruptedError, ProviderRecoverableError, ProviderConfigurationError):
            raise
        except Exception as exc:  # noqa: BLE001 本地确定性异常（解析/协议）重试无意义，记类型后按不可用处理
            return VisionCapability(VISION_UNAVAILABLE, "probe_unavailable", f"live_probe_failed:{type(exc).__name__}")
        answers = [
            str(block["input"].get("color") or "")
            for block in (getattr(response, "tool_use_blocks", None) or ())
            if isinstance(block, dict) and block.get("name") == _PROBE_TOOL_NAME and isinstance(block.get("input"), dict)
        ]
        if answers and answers[0] == color:
            return VisionCapability(VISION_SUPPORTED, "probe_supported", f"probe_color_match:attempt_{attempt}")
        evidence = "probe_wrong_color" if answers else "probe_no_tool_call"
    return VisionCapability(VISION_INCONCLUSIVE, "probe_inconclusive", evidence)
