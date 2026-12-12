"""资产查询按已排序的可见结果分页，详情留给单项读取。"""
from __future__ import annotations

from typing import TypeVar

_Row = TypeVar("_Row")


def asset_page(rows: list[_Row], params: dict, *, default: int = 8) -> tuple[list[_Row], dict]:
    offset = max(0, int(params.get("offset") or 0))
    limit = max(1, min(int(params.get("limit") or default), 8))
    page = rows[offset:offset + limit]
    end = offset + len(page)
    more = end < len(rows)
    return page, {
        "total": len(rows),
        "offset": offset,
        "has_more": more,
        "next_offset": end if more else None,
        "page_hint": f"需要更多时保留原条件，传 offset={end}。" if more else "已到末页。",
    }
