"""推理档位及其换算表，供派工字段与模型请求共用。"""
from __future__ import annotations

from dataclasses import dataclass

from ..common.fast_dataclass import fast_frozen


# LLM: 表项只声明用户标签、两个 effort 方言的候选顺序及原始预算；不持有模型配置、不发请求。
# 类用途: 把一个用户档位的所有换算放在同一行，避免菜单、回执与发送各自写一套规则。
@fast_frozen
@dataclass(frozen=True, slots=True)
class _ReasoningLevelRule:
    label: str
    effort: tuple[str, ...]
    responses: tuple[str, ...]
    budget: int


_REASONING_LEVEL_RULES = {
    "auto": _ReasoningLevelRule("自动（服务商默认）", (), (), 0),
    "off": _ReasoningLevelRule("关闭思考", (), ("none", "minimal"), 0),
    "low": _ReasoningLevelRule("低", ("low",), ("low",), 2048),
    "medium": _ReasoningLevelRule("中", ("medium",), ("medium",), 6144),
    "high": _ReasoningLevelRule("高", ("high",), ("high",), 12288),
    "xhigh": _ReasoningLevelRule("超高", ("high",), ("xhigh", "high"), 24576),
    "max": _ReasoningLevelRule("最高", ("max", "high"), ("max", "xhigh", "high"), 1 << 20),
    "ultra": _ReasoningLevelRule("极限", ("max", "high"), ("ultra", "max", "xhigh", "high"), 1 << 20),
}
REASONING_LEVELS = tuple(_REASONING_LEVEL_RULES)
