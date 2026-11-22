

from __future__ import annotations

import json
import time
from dataclasses import asdict, is_dataclass

from ..agent.agent_core.subagent import SpawnSubagentsParams
from ..agent.agent_core.subagent.spawn_flow import SUBAGENT_SPAWN_DEFAULT_COUNT
from ..agent.common.display_width import display_width, truncate_display
from ..agent.startup_recovery import is_recent_board_item
from ..agent.subagents.models import SubAgentBoardOptions
from .common import int_arg_or_default, make_agent
from .local_status_snapshot import _STATUS_FILE_BYTES
from .shared_progress import (
    format_shared_progress_lines,
    format_takeover_view_lines,
    shared_progress_for_board,
)

# 参数减量第 3 批：子代理命令（board/plan-actions/patches/due-check…）的默认条数不再是配置项，--limit 仍优先。
SUBAGENT_CLI_DEFAULT_COUNT = 20

# 看板里 goal 文本预览最多 180 字符
_BOARD_GOAL_PREVIEW_CHARS = 180


def _print_takeover_view(panels: list[dict]) -> None:
    print("Takeover View")
    for line in format_takeover_view_lines(panels):
        print(line)


def _task_jsonable(task):
    if is_dataclass(task):
        return asdict(task)
    return getattr(task, "__dict__", {"value": str(task)})


def cmd_spawn(args) -> int:

    agent = make_agent(args)
    tasks = agent.spawn_subagents(
        params=SpawnSubagentsParams(
            goal=args.goal,
            count=int_arg_or_default(args, "count", SUBAGENT_SPAWN_DEFAULT_COUNT),
            role=getattr(args, "role", "worker"),
            agent_name=getattr(args, "agent_name", ""),
        )
    )
    for task in tasks:
        print(json.dumps(_task_jsonable(task), ensure_ascii=False))
    return 0


def cmd_subagents(args) -> int:

    agent = make_agent(args)
    limit = int_arg_or_default(args, "limit", SUBAGENT_CLI_DEFAULT_COUNT)
    board = agent.subagents.board.write_board(
        options=SubAgentBoardOptions(
            recent_limit=limit,
            status=args.status or "",
            owner=args.owner or "",
            root_id=args.root_id or "",
        ),
        # 落盘快照不得超过 `my-agent status` 的读取上限；读写两端共用同一个数值来源。
        max_bytes=_STATUS_FILE_BYTES,
    )
    current_hot = _current_hot_items(board.hot_list)
    items = _visible_board_items(args, board, current_hot)
    print("SUBAGENT BOARD")
    historical_hot = max(0, len(board.hot_list) - len(current_hot))
    print(f"total={board.summary.get('total', 0)} hot={len(current_hot)} historical_hot={historical_hot}")
    print("current_summary=" + json.dumps(_visible_summary([*current_hot, *board.recent[:limit]]), ensure_ascii=False, sort_keys=True))
    print("history_summary=" + json.dumps(board.summary, ensure_ascii=False, sort_keys=True))
    panels = shared_progress_for_board(agent, board, purpose="subagents_board")
    _print_shared_progress(panels)
    _print_takeover_view(panels)
    if not items:
        print("没有匹配的子代理记录。")
        return 0
    for item in items[:limit]:
        flags = ",".join(item.risk_flags) if item.risk_flags else "ok"
        print(
            f"- {item.id} status={item.status} verify={item.verification_status} "
            f"channel={item.channel_status} depth={item.depth} "
            f"owner={item.owner or 'none'} final={item.final_owner or 'none'} "
            f"evidence={item.evidence_count} requests={item.open_request_count} "
            f"gaps={item.open_gap_count} flags={flags} :: {_goal_preview(item.goal)}"
        )
    print(f"\n已写入: {agent.subagents.workspace / 'subagent_board.json'}")
    print(f"已写入: {agent.subagents.workspace / 'SUBAGENT_BOARD.md'}")
    return 0


def _print_shared_progress(panels: list[dict]) -> None:
    print("Shared Progress")
    for line in format_shared_progress_lines(panels):
        print(line)


def _current_hot_items(items: list) -> list:
    now = time.time()
    return [item for item in items if is_recent_board_item(item, now=now)]


def _visible_board_items(args, board, current_hot: list) -> list:
    if getattr(args, "all", False) or getattr(args, "status", None) or getattr(args, "owner", None) or getattr(args, "root_id", None):
        return board.items if getattr(args, "all", False) else board.hot_list or board.recent
    return current_hot or board.recent


def _visible_summary(items: list) -> dict:
    by_status: dict[str, int] = {}
    for item in items:
        status = str(getattr(item, "status", "") or "UNKNOWN")
        by_status[status] = by_status.get(status, 0) + 1
    return {"visible_total": len(items), "by_status": by_status}


def _goal_preview(value: object) -> str:
    text = str(value or "").replace("\n", " ").strip()
    # 预算按显示列宽 + 字形簇边界截断(审计 #22):CJK 预览不再忽长忽短,emoji/组合字形不被切碎
    if display_width(text) <= _BOARD_GOAL_PREVIEW_CHARS:
        return text
    return truncate_display(text, _BOARD_GOAL_PREVIEW_CHARS).rstrip() + "..."


# LLM: 只把“运行记录不存在”转成中文原因、查看命令与退出码 2；其它读取故障照常上抛，不吞成“不存在”。
# 函数用途: 读取单个子代理运行记录；记录不存在时打印提示并返回 None，调用方据此返回 2。
def load_cli_subagent_task(agent, run_id: str):
    try:
        return agent.subagents.load(run_id)
    except FileNotFoundError:
        print(f"子代理运行记录不存在：{run_id}。可运行 `my-agent subagents --all` 查看全部运行 ID。")
        return None


def cmd_subagent_detail(args) -> int:

    agent = make_agent(args)
    task = load_cli_subagent_task(agent, args.run_id)
    if task is None:
        return 2
    print(
        json.dumps(
            _task_jsonable(task), ensure_ascii=False, indent=2,
        )
    )
    return 0
