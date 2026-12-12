from __future__ import annotations

from typing import Any


# LLM: 只读投影：每个 MCP 客户端的服务名、是否在跑、最近一次发布结果（published / rejected / unavailable 与原因码、提醒）。
#   不含命令、环境或路径；插件客户端也在列表里（没经这条发布链的 publication 为 None）。
# 函数用途: 给状态面板和测试一个结构化的 MCP 服务状态清单。
def mcp_server_facts(registry: Any) -> list[dict[str, Any]]:
    facts = []
    for client in tuple(getattr(registry, "_mcp_clients", ()) or ()):
        publication = getattr(client, "publication", None)
        facts.append({"server": client.config.name, "running": bool(client.is_running()),
                      "publication": publication.as_dict() if publication is not None else None})
    return facts
