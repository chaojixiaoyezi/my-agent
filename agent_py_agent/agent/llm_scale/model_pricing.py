"""分模型 USD 计价(审计 #19 之成本部分):token 之外按真实单价换算成钱,可审计、可跨模型对齐。

给上市公司多租户计费需可审计"公司 X 本月花多少钱";贵/便宜模型单价差几十倍,只有 token 数无法
换算成钱或跨模型对齐成本。本模块:按 USD / 百万 token 配单价(input/output 分开,主流模型差异大),
未知模型回退保守默认并告警(不静默当 0,不低估成本);单价可经 env AGENT_MODEL_PRICING 或
set_pricing() 覆盖(billing 关键场景由运维配精确价)。持久化 cost/token；Anthropic SDK
total_cost_usd。

注:这是 #19 成本闸里能独立落地的核心(表 + cost_usd);把成本累加到 run/tenant 并做 USD 双口径
预算熔断需接 admission/核心循环,与热路径 metrics 一并留专项。

自部署模型(60-TUI 2026-11-27:Colab vLLM 上的 qwen3.6-35b-a3b 按保守默认累计出 7,433 美元虚假成本):
没配单价、且端点是自部署/本机地址的模型不按保守默认记 USD(self_hosted_unpriced)。判定只看端点地址事实,
宁可漏判也不误判:漏判只是沿用保守默认(多算),误判才会把商用模型的花费漏记。配了单价(表/前缀/env/set_pricing)
的模型永远按单价计,与端点无关;商用或云端点上的未知模型仍按保守默认计并告警。
"""

from __future__ import annotations

import ipaddress
import logging
import os
import threading
from dataclasses import dataclass
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelPrice:
    input_per_mtok_usd: float   # 每百万输入 token 美元（普通输入；缓存档缺失时也作为回落价）
    output_per_mtok_usd: float  # 每百万输出 token 美元
    # 缓存分档：None = 该模型未声明缓存单价。缺失时按普通输入价估算并标 partial，
    # 既不假装精确，也不把缓存当免费（Anthropic 兼容的读写档与 OpenAI 的命中折扣都不同价）。
    cache_read_per_mtok_usd: float | None = None
    cache_write_per_mtok_usd: float | None = None


# 默认单价(USD / 1M tokens,公开 list price 量级,可被 env/set_pricing 覆盖)。键用模型 ID 前缀,
# 带日期后缀的完整 ID(claude-haiku-4-5-20251001)按最长前缀匹配。
_DEFAULT_PRICING: dict[str, ModelPrice] = {
    "claude-opus-4": ModelPrice(15.0, 75.0),
    "claude-sonnet-4": ModelPrice(3.0, 15.0),
    "claude-haiku-4": ModelPrice(1.0, 5.0),
    "claude-fable-5": ModelPrice(3.0, 15.0),
    # 国产自部署模型(公开 list price 量级估值;精确计费用 env AGENT_MODEL_PRICING 覆盖)。
    # 默认主模型 MiniMax-M2.7 走 "MiniMax" 前缀,避免每次调用刷"未知模型"告警 + 按最贵档高估成本。
    "MiniMax": ModelPrice(0.30, 1.20),
    "mimo": ModelPrice(0.30, 1.20),
    "gpt-6": ModelPrice(2.50, 10.0),
    "gpt-5": ModelPrice(2.00, 8.0),
    "gpt-4": ModelPrice(2.50, 10.0),
    "deepseek": ModelPrice(0.27, 1.10),
}
_DEFAULT_PRICE = ModelPrice(15.0, 75.0)  # 未知模型:保守按最贵档估,不低估成本
_OVERRIDES: dict[str, ModelPrice] = {}
_WARNED_UNKNOWN_MODELS: set[str] = set()
_PRICING_LOCK = threading.Lock()


def set_pricing(model: str, price: ModelPrice) -> None:
    """运维/配置覆盖某模型单价(billing 关键场景配精确价)。"""
    key = (model or "").strip()
    with _PRICING_LOCK:
        _OVERRIDES[key] = price


def _pricing_table() -> dict[str, ModelPrice]:
    with _PRICING_LOCK:
        return {**_DEFAULT_PRICING, **_OVERRIDES}


def resolve_price(model: str) -> ModelPrice:
    """解析模型单价:精确 → 最长前缀(容带日期后缀的 ID)→ 保守默认(告警,不低估)。"""
    table = _pricing_table()
    key = (model or "").strip()
    if key in table:
        return table[key]
    candidates = [name for name in table if key.startswith(name)]
    if candidates:
        return table[max(candidates, key=len)]
    with _PRICING_LOCK:
        should_warn = key not in _WARNED_UNKNOWN_MODELS
        _WARNED_UNKNOWN_MODELS.add(key)
    if should_warn:
        logger.warning("未知模型 '%s' 无配置单价,按保守默认计 USD 成本(不低估)", key)
    return _DEFAULT_PRICE


# LLM: 这些主机名后缀只可能指向运营者自己跑的服务，云厂商 API 不会挂在下面：
#   .localhost(RFC 6761)、.local(mDNS)、.internal(ICANN 私用顶级域)、.home.arpa(RFC 8375) 只在本机/内网解析；
#   .trycloudflare.com 与 ngrok 系域名是开发者临时隧道，只把运营者本机或 Colab 上的源站暴露出来。
_SELF_HOSTED_HOST_SUFFIXES = (
    ".localhost", ".local", ".internal", ".home.arpa",
    ".trycloudflare.com", ".ngrok.io", ".ngrok.app", ".ngrok-free.app", ".ngrok-free.dev",
)


# LLM: 只解析 URL 主机名，不发网络、不做 DNS；IP 字面量按"是否全球可路由"判（回环/私网/链路本地/CGNAT/ULA 都不是），
#   不带点的单段主机名只能经本机 hosts 或内网/容器 DNS 解析（如 docker 里的 vllm:8000），也算自部署。解析失败按非自部署。
# 函数用途: 判断模型端点是否是自部署/本机地址。
def is_self_hosted_endpoint(api_base: str) -> bool:
    try:
        host = (urlsplit(str(api_base or "")).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    try:
        address = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return host == "localhost" or "." not in host or host.endswith(_SELF_HOSTED_HOST_SUFFIXES)
    mapped = getattr(address, "ipv4_mapped", None)
    return not (mapped or address).is_global


# 函数用途: 判断模型是否有显式单价（精确或最长前缀命中内置表、env 或 set_pricing 覆盖），不含保守默认。
def has_configured_price(model: str) -> bool:
    table = _pricing_table()
    key = (model or "").strip()
    return bool(key) and (key in table or any(key.startswith(name) for name in table))


# LLM: 保守默认价的本意是"商用模型价格未知时不低估"；自部署模型按 token 不产生供应商账单，套保守默认只会制造虚假成本
#   并误触按成本设的告警。所以只有"没配单价 + 端点是自部署地址"两条同时成立才免计；配了单价永远按单价计。
# 函数用途: 判断这次调用是否属于自部署端点上没配单价的模型（调用方据此不记保守默认 USD）。
def self_hosted_unpriced(model: str, api_base: str) -> bool:
    return bool(api_base) and is_self_hosted_endpoint(api_base) and not has_configured_price(model)


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    """按 (模型, 输入/输出 token) 算 USD 成本。负值按 0;六位小数(分级以下精度)。"""
    price = resolve_price(model)
    cost = max(0, input_tokens) / 1_000_000 * price.input_per_mtok_usd
    cost += max(0, output_tokens) / 1_000_000 * price.output_per_mtok_usd
    return round(cost, 6)


# LLM: 计费档位互斥：普通输入 = 总输入 − 缓存命中 − 缓存写入（下限 0），缓存两档各自乘自己的价；
# 未声明缓存价的模型回落普通输入价并把 partial 置 True（调用方据此标注"估算不完整"）。
# 函数用途: 按归一用量分档估算 USD 成本，并返回是否用了回落价。
def cost_usd_breakdown(
    model: str,
    *,
    input_tokens: int,
    cached_input_tokens: int = 0,
    cache_creation_input_tokens: int = 0,
    output_tokens: int = 0,
) -> tuple[float, bool]:
    price = resolve_price(model)
    total_input = max(0, int(input_tokens or 0))
    cache_read = max(0, min(int(cached_input_tokens or 0), total_input))
    cache_write = max(0, min(int(cache_creation_input_tokens or 0), total_input - cache_read))
    plain_input = max(0, total_input - cache_read - cache_write)

    partial = False
    read_price = price.cache_read_per_mtok_usd
    if cache_read and read_price is None:
        read_price, partial = price.input_per_mtok_usd, True
    write_price = price.cache_write_per_mtok_usd
    if cache_write and write_price is None:
        write_price, partial = price.input_per_mtok_usd, True

    cost = plain_input / 1_000_000 * price.input_per_mtok_usd
    cost += cache_read / 1_000_000 * (read_price or 0.0)
    cost += cache_write / 1_000_000 * (write_price or 0.0)
    cost += max(0, int(output_tokens or 0)) / 1_000_000 * price.output_per_mtok_usd
    return round(cost, 6), partial


def _apply_env_entry(entry: str) -> None:
    """解析一条 env 单价项 'model:input/output[/cache_read/cache_write]'(USD per Mtok)。
    缓存两档可省略（省略即未声明，估算时回落普通输入价并标 partial）；非法项忽略并告警。"""
    name, _, spec = entry.partition(":")
    parts = spec.split("/")
    if len(parts) not in {2, 4}:
        logger.warning("忽略非法 AGENT_MODEL_PRICING 项: %r", entry)
        return
    try:
        price = ModelPrice(
            float(parts[0]),
            float(parts[1]),
            cache_read_per_mtok_usd=float(parts[2]) if len(parts) == 4 else None,
            cache_write_per_mtok_usd=float(parts[3]) if len(parts) == 4 else None,
        )
    except ValueError:
        logger.warning("忽略非法 AGENT_MODEL_PRICING 项: %r", entry)
        return
    with _PRICING_LOCK:
        _OVERRIDES[name.strip()] = price


def load_env_pricing() -> None:
    """从 env AGENT_MODEL_PRICING 加载单价覆盖,格式 'm1:in/out,m2:in/out'。导入时调一次。"""
    raw = os.environ.get("AGENT_MODEL_PRICING", "").strip()
    for entry in raw.split(",") if raw else []:
        if entry.strip():
            _apply_env_entry(entry.strip())


load_env_pricing()
