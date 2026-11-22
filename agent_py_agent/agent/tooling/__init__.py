from __future__ import annotations

"""Tooling package marker.

Runtime code imports concrete tools from their owning modules so importing a
small data model never initializes the filesystem, web, registry, or artifact
tool stack.
"""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import (
        BaseTool,
        BaseToolSearchProvider,
        HybridToolRetriever,
        KeywordToolSearchProvider,
        ToolFailureStage,
        ToolHandlerOutcome,
        ToolModelSpec,
        ToolRuntime,
        ToolRuntimePolicy,
        ToolRuntimeSnapshot,
        ToolSearchHit,
        TrustedParameterBinding,
        VectorToolSearchProvider,
    )

__all__ = [
    "BaseTool",
    "BaseToolSearchProvider",
    "HybridToolRetriever",
    "KeywordToolSearchProvider",
    "ToolHandlerOutcome",
    "ToolFailureStage",
    "ToolModelSpec",
    "ToolRuntime",
    "ToolRuntimePolicy",
    "ToolRuntimeSnapshot",
    "ToolSearchHit",
    "TrustedParameterBinding",
    "VectorToolSearchProvider",
]


def __getattr__(name: str):
    # 管道事件泵等独立子模块无需加载工具模型和检索依赖。
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(".models", __name__), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
