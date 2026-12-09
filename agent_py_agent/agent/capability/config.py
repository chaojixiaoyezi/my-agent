"""能力域公开配置入口，字段及解析由配置域统一提供。"""
from __future__ import annotations

from ..settings.capability_config import (
    DEFAULT_FEISHU_OAUTH_SCOPES,
    FEISHU_USER_OPTIONAL_SCOPES,
    FEISHU_USER_SCOPES,
    CapabilityConfig,
    load_capability_config,
    load_capability_config_report,
)

__all__ = [
    "DEFAULT_FEISHU_OAUTH_SCOPES",
    "FEISHU_USER_OPTIONAL_SCOPES",
    "FEISHU_USER_SCOPES",
    "CapabilityConfig",
    "load_capability_config",
    "load_capability_config_report",
]
