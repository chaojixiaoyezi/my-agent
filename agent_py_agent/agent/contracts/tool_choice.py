"""跨模型供应商使用的单轮工具选择合同。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from ..common.fast_dataclass import fast_frozen, slot_setter

ToolChoiceMode = Literal["auto", "required", "specific", "none"]
_TOOL_CHOICE_MODES = frozenset({"auto", "required", "specific", "none"})


@fast_frozen
@dataclass(frozen=True, slots=True)
class ToolChoice:
    """Provider-independent tool selection for one model turn."""

    mode: ToolChoiceMode = "auto"
    tool_name: str = ""
    reason: str = ""

    def __post_init__(self) -> None:
        mode = str(self.mode or "").strip().lower()
        name = str(self.tool_name or "").strip()
        if mode not in _TOOL_CHOICE_MODES:
            raise ValueError(f"invalid tool choice mode: {mode}")
        if mode == "specific" and not name:
            raise ValueError("specific tool choice requires tool_name")
        if mode != "specific" and name:
            raise ValueError(f"{mode} tool choice cannot carry tool_name")
        _set_choice_mode(self, mode)
        _set_choice_tool_name(self, name)
        _set_choice_reason(self, str(self.reason or "").strip())

    @classmethod
    def auto(cls, reason: str = "") -> ToolChoice:
        return cls("auto", reason=reason)

    @classmethod
    def required(cls, reason: str = "") -> ToolChoice:
        return cls("required", reason=reason)

    @classmethod
    def specific(cls, tool_name: str, reason: str = "") -> ToolChoice:
        return cls("specific", tool_name=tool_name, reason=reason)

    @classmethod
    def none(cls, reason: str = "") -> ToolChoice:
        return cls("none", reason=reason)


_set_choice_mode = slot_setter(ToolChoice, "mode")
_set_choice_tool_name = slot_setter(ToolChoice, "tool_name")
_set_choice_reason = slot_setter(ToolChoice, "reason")


__all__ = ["ToolChoice", "ToolChoiceMode"]
