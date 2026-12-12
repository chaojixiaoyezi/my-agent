from __future__ import annotations

from dataclasses import dataclass


# LLM: 映射只来自官方 get_node 返回；模型不能提供 canonical token、owner 或 ACL，原输入仅用于准确显式许可匹配。
# 类用途: 保存当前云操作的原资源与实际业务对象，避免重复解析或把定位结果当成授权。
@dataclass(frozen=True)
class CloudResource:
    resource_type: str
    resource_token: str
    source_type: str
    source_token: str
    wiki_data: dict | None = None
