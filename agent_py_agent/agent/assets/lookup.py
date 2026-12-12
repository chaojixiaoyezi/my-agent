"""资产查询按已排序的可见结果分页，详情留给单项读取。"""
from __future__ import annotations

from typing import TypeVar

_Row = TypeVar("_Row")


def asset_page(rows: list[_Row], params: dict, *, default: int = 8, max_limit: int = 8) -> tuple[list[_Row], dict]:
    offset = max(0, int(params.get("offset") or 0))
    limit = max(1, min(int(params.get("limit") or default), max_limit))
    page = rows[offset:offset + limit]
    return page, asset_page_info(len(rows), offset, len(page))


def asset_page_info(total: int, offset: int, count: int) -> dict:
    """按实际返回条数推进，避免大小预算截短一页时跳过条目。"""
    end = offset + count
    more = end < total
    return {
        "total": total,
        "offset": offset,
        "has_more": more,
        "next_offset": end if more else None,
        "page_hint": f"需要更多时保留原条件，传 offset={end}。" if more else "已到末页。",
    }
