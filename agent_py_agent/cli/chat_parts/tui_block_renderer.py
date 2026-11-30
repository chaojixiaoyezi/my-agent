# LLM: 本模块是 TuiViewSnapshot 到 prompt_toolkit formatted lines 的唯一 block renderer；不得读取原始模型文本猜工具、权限或生命周期。
# 模块用途: 生成消息、领域计时尾标和只读提示；按需导入纯formatter，缓存保持真实状态变化可见。

from __future__ import annotations

import hashlib
import math
from bisect import bisect_left
from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import Any

from wcwidth import wcswidth

from ...agent.contracts.protocol_status import SUBAGENT_ENDED_STATUSES
from ...agent.conversation.compact_progress import (
    COMPACT_SOURCE_ACTIVE_TURN,
    COMPACT_SOURCE_TRANSCRIPT,
    COMPACT_SOURCE_TURN_LOCAL,
)
from .tui_markdown import (
    FormattedLine,
    Fragment,
    MarkdownRenderContext,
    display_width_fragments,
    display_width_text,
    fragments_text,
    render_markdown,
    sanitize_terminal_text,
    wrap_fragments,
)
from .tui_model_metrics import render_model_metrics
from .tui_safe_lines import SafeFormattedLine, SafeFormattedLines
from .tui_view_model import (
    TuiBlock,
    TuiContextUsage,
    TuiPendingSteer,
    TuiPermissionOverlay,
    TuiQueuedInput,
    TuiSyncObservation,
    TuiViewSnapshot,
)

# 欢迎卡片最大宽度 95 字符
WELCOME_CARD_MAX_WIDTH_CHARS = 95
# 工具输出预览最多 6 行
TOOL_PREVIEW_MAX_LINE_COUNT = 6
# 富文本工具输出预览最多 12 行
TOOL_RICH_PREVIEW_MAX_LINE_COUNT = 12
# 富文本工具输出展开最多 40 行
TOOL_RICH_EXPANDED_MAX_LINE_COUNT = 40
# 写文件预览最多 10 行
WRITE_PREVIEW_MAX_LINE_COUNT = 10
# 用户消息渲染预览最多 10000 字符，超出折叠为摘要
USER_MESSAGE_MAX_CHARS = 10_000
# 用户长消息预览保留开头 2500 字符
USER_MESSAGE_HEAD_CHARS = 2_500
# R2-1: 模型/工具输出洪水(如 seq 5000)若全量渲染会拖垮 TUI——渲染层截断,
# 只裁 UI 投影, canonical block.text 原文保留(与 _bounded_user_text 同思路)。
_ASSISTANT_RENDER_MAX_LINE_COUNT = 200
# 助手消息详情展开最多渲染 2000 行
_ASSISTANT_RENDER_DETAIL_MAX_LINE_COUNT = 2_000
# R256: 行数上限挡不住"无换行巨行"——单行 1M 字符仍会整段进 Markdown 排版（实测 494ms/帧、
# 生成 17773 显示行）。字符预算必须在排版前生效，与用户消息路径（USER_MESSAGE_MAX_CHARS）对齐；
# 只裁显示投影，canonical block.text 与发给模型的上下文都不受影响，完整原文仍走 Ctrl+E 分页。
_ASSISTANT_RENDER_MAX_CHARS = 10_000
# 助手消息详情展开最多渲染 40000 字符
_ASSISTANT_RENDER_DETAIL_MAX_CHARS = 40_000
# 活动思考内容的默认可见行数上限（终端交互 行为：灰色实时可见；
# 超长折叠为提示行，Ctrl+O 看全部）。
_THINKING_LIVE_MAX_LINE_COUNT = 50
# 工具消息渲染最多 200 行，超出折叠为提示行
_TOOL_RENDER_MAX_LINE_COUNT = 200
# 工具消息详情展开最多渲染 2000 行
_TOOL_RENDER_DETAIL_MAX_LINE_COUNT = 2_000
# 工具消息详情展开最多渲染 40000 字符
_TOOL_RENDER_DETAIL_MAX_CHARS = 40_000
# 用户长消息预览保留结尾 2500 字符
USER_MESSAGE_TAIL_CHARS = 2_500
# 等待超过 30 秒后 spinner 切换为带耗时指标的显示
SPINNER_METRICS_AFTER_SECONDS = 30.0
# 等待超过 3 秒后开始显示 spinner 动画
SPINNER_STALL_AFTER_SECONDS = 3.0
# 排队输入预览最多 3 行，超出折叠为有界摘要
PENDING_INPUT_PREVIEW_LINE_COUNT = 3
# LLM: 少量回执保持完整预览；超过阈值后必须切成固定摘要，避免大量排队输入把
# prompt_toolkit HSplit 的最小高度撑过终端并退化成 `Window too small`。
# 常量用途: 控制输入框附近何时从逐条预览切换为有界队列摘要，不改变真实队列内容。
INPUT_RECEIPT_EXPANDED_ITEM_COUNT = 4
# 折叠的 todo 列表最多展开 4 项
TODO_COLLAPSED_MAX_ITEM_COUNT = 4
TERMINAL_RENDER_PHASES = frozenset({"completed", "failed", "interrupted"})
FOCUSED_AGENT_TERMINAL_STATUSES = frozenset(
    {
        "DONE",
        "FAILED",
        "BLOCKED",
        "CHANNEL_ERROR",
        "TIMEOUT",
        "CANCELLED",
        "ABANDONED",
        "TAKEN_OVER",
    }
)
SPINNER_GLYPHS = ("✻", "✢", "✶")
SPINNER_WORDS = (
    "Working",
    "Wrangling",
    "Vibing",
    "Sprouting",
    "Sautéing",
    "Brewing",
    "Thinking",
)
SPINNER_TIPS = (
    "Start with a small task, ask my-agent for a plan, then verify its edits",
    "Use /status to inspect the current session before a long-running task",
    "Press Esc to interrupt the active turn without closing this session",
)
HELP_SHORTCUT_GROUPS = (
    (
        "/ for commands",
        "@ for file paths",
        "/btw for side question",
    ),
    (
        "double tap esc to clear input",
        "ctrl + g back from child",
        "ctrl + o for detailed transcript",
        "ctrl + t to expand tasks",
        "ctrl + r to search prompts",
        "meta + enter for newline",
    ),
    (
        "ctrl + s to stash prompt",
        "F6 切换原生复制/滚轮",
        "Shift+F6 / Esc+M 同样切换",
        "page up/down to scroll",
        "ctrl + l to redraw",
        "ctrl + c/d twice to exit",
    ),
)
# LLM: 欢迎头像照参考图画成像素画：兔耳金发少女抱红纸伞蹲坐草地，左下小白兔捧胡萝卜啃。
#   每两行像素合成一行终端字符，"▀" 前景取上像素、背景取下像素；这里只产出 tui-avatar-* 样式类，
#   颜色全部定义在 tui_ui_setup._make_tui_style，同名 "-bg" 背景类也在那里由前景色派生。
# 常量用途: 像素键到头像样式类后缀的映射；"." 是透明像素，露出终端底色。
_AVATAR_PIXEL_STYLES = {
    "W": "ear",  # 白：兔耳、小兔、衣领、眼睛高光、鞋上绒球
    "w": "ear-shade",  # 浅灰：白色部位的轮廓
    "p": "ear-inner",  # 粉：耳内
    "H": "hair",
    "h": "hair-shade",  # 发丝阴影与头发轮廓
    "L": "hair-light",  # 头顶光环
    "T": "hair-tip",  # 发梢
    "F": "face",  # 脸、手、腿
    "q": "ribbon",  # 腮红、舌头
    "E": "eye",
    "e": "iris",
    "R": "red",  # 上衣、鞋、发饰、额心菱形、嘴、伞骨
    "r": "umbrella",
    "G": "gold",  # 发饰花心、伞尖、伞柄铜头
    "s": "shaft",
    "O": "dress",  # 袖口
    "K": "skirt",
    "k": "skirt-fold",
    "C": "carrot",
    "c": "carrot-shade",
    "V": "grass-light",
    "v": "grass",
    "g": "grass-dark",
    "n": "bunny",  # 小兔脚垫的粉白
}
# 常量用途: 单元格上像素写这些键时整格换成点缀字形（伞骨、小兔眯眼、草地小花），背景取下像素颜色。
_AVATAR_GLYPHS = {"/": ("╱", "red"), "^": ("^", "eye"), "*": ("✿", "ear-inner")}
# 常量用途: 宽卡头像像素图，30 列 × 24 像素，合成 12 行终端字符。
_BUNNY_GIRL_PIXELS = (
    ".....wwww...........wWw.......",
    "....wWWWWww........wWpWw.....G",
    "....wWppWWWww......wWpWw..../.",
    ".....wWWpppWW.HHHHHwWpWw......",
    "......wwWWWpWHLLLLLHWpW....//.",
    "..........RHLHHHHHHHLHHHR.rrr.",
    ".........RGRHHHHHHHHHHHRGR///.",
    "..........RHHHHFFRFFHHHHR.rrr.",
    "..........hHHEEEFFFEEEHHh///..",
    "..........hHFEWEFFFEWEFHhrrr..",
    "..w...w...hHFeeeFFFeeeFH///...",
    ".wWw.wWw..hHFqFFRRRFFqFHrrr...",
    ".wpw.wpw..hHHFFFFqFFFFH///....",
    ".wpw.wpw..hHHRWWRRRWWRHrrr....",
    ".wWWWWWw..hHRRRRRRRRRR///.....",
    "wWWWWWWWw.TRRRRRRRROFFrrr.....",
    "wW^WWW^Ww..KKKKKKKKOFF/.......",
    "wqWWCWWqw..KKKKKKKKKKKr.......",
    ".wWWCcWw...KKKKKKKKKKG........",
    "wWwCCcwWw...KKKKKKKK.s........",
    "wnWgvgWnw....FF..FF.s..V.V....",
    "VVVVVVVVVVVVWRRVVRRWGVVVVVVVVV",
    "vvvvvvvvv*vvvvvvvvvvvvvvvv*vvv",
    "gvvvvgvvvvvvvvvgvvvvvvvvvgvvvg",
)
# 常量用途: 窄终端头像像素图，24 列 × 20 像素，合成 10 行终端字符。
_BUNNY_GIRL_COMPACT_PIXELS = (
    "....www.........wWw.....",
    "...wWWWww......wWpWw...G",
    "...wWppWWw.....wWpWw../.",
    "....wWWppWHHHHHwWpWw....",
    ".....wwWRHHLLLLLWpWHR.//",
    ".......RGRLHHHHHLHHRGRrr",
    "........RHHHFFRFFHHHR///",
    "........hHFEEFFFEEFHhrrr",
    ".w...w..hHFWEFFFWEFH///.",
    "wWw.wWw.hHFeeFFFeeFHrrr.",
    "wpw.wpw.hHFqFRRRFqF///..",
    "wpWWWpw.hHHFFFqFFFHrrr..",
    "wW^W^Ww.hHRWWRRRWW///...",
    "wqWWWqw.TRRRRRROFFrrr...",
    ".wWCWw...KKKKKKKFF/.....",
    "wWCCcWw..KKKKKKKKKr.....",
    "wngvgnw...KKKKKKKG......",
    ".wWWWw.....F...F.s......",
    "VVVVVVVVVVWRVVVRWGVVV*VV",
    "vvvvvvgvvvvvvvvvvvgvvvvv",
)


# LLM: 只按像素键查样式类，相邻同样式的格子并成一个 fragment；整行显示宽度恒等于像素列数。
# 函数用途: 把两行一组的像素图转换成终端半块字符的多色 formatted lines。
def _avatar_lines(pixels: tuple[str, ...]) -> tuple[FormattedLine, ...]:
    lines: list[FormattedLine] = []
    for top_row, bottom_row in zip(pixels[0::2], pixels[1::2]):
        fragments: list[Fragment] = []
        for top, bottom in zip(top_row, bottom_row):
            under = "" if bottom == "." else f" class:tui-avatar-{_AVATAR_PIXEL_STYLES[bottom]}-bg"
            if top in _AVATAR_GLYPHS:
                glyph, role = _AVATAR_GLYPHS[top]
                style, char = f"class:tui-avatar-{role}{under}", glyph
            elif top == "." and bottom == ".":
                style, char = "", " "
            elif top == ".":
                style, char = f"class:tui-avatar-{_AVATAR_PIXEL_STYLES[bottom]}", "▄"
            elif top == bottom:
                style, char = f"class:tui-avatar-{_AVATAR_PIXEL_STYLES[top]}", "█"
            else:
                style, char = f"class:tui-avatar-{_AVATAR_PIXEL_STYLES[top]}{under}", "▀"
            if fragments and fragments[-1][0] == style:
                fragments[-1] = (style, fragments[-1][1] + char)
            else:
                fragments.append((style, char))
        lines.append(tuple(fragments))
    return tuple(lines)


TERMINAL_BUNNY_AVATAR = _avatar_lines(_BUNNY_GIRL_PIXELS)
TERMINAL_BUNNY_AVATAR_COMPACT = _avatar_lines(_BUNNY_GIRL_COMPACT_PIXELS)


# LLM: TuiRenderContext 固定所有会影响 golden 的显示输入，时钟/尺寸/品牌都不能从全局隐式读取。
# 类用途: 指定渲染宽度、模式、动画与后台驻留计数，不授予任务状态变更权。
@dataclass(frozen=True)
class TuiRenderContext:
    width: int
    agent_name: str = "my-agent"
    version: str = "0.3.0"
    model_name: str = ""
    workspace: str = ""
    detailed_transcript: bool = False
    show_all: bool = False
    spinner_index: int = 0
    now: float = 0.0
    status_started_at: float = 0.0
    status_last_event_at: float = 0.0
    context_tokens: int = 0
    context_usage: TuiContextUsage | None = None
    model_metrics: tuple[tuple[str, object], ...] = ()
    compact_count: int = 0
    output_tokens: int = 0
    has_active_tools: bool = False
    notice: str = ""
    background_sync_failed: bool = False
    background_sync_observation: TuiSyncObservation | None = None
    has_stash: bool = False
    is_pasting: bool = False
    help_open: bool = False
    todos_expanded: bool = False
    mouse_capture_enabled: bool = True
    focused_agent_run_id: str = ""
    focused_agent_name: str = "main"
    focused_agent_status: str = ""
    selected_agent_run_id: str = ""
    expanded_goal_id: str = ""
    agent_view_depth: int = 0
    # 当前查看的子代理已被接替时的接替者 run_id；放在末尾保留位置参数兼容性。
    focused_agent_replaced_by: str = ""
    # 当前查看的子代理的失败类型专属标签（Gateway 算好的 failure_label）；放在末尾保留位置参数兼容性。
    focused_agent_failure_label: str = ""
    background_process_count: int = 0
    background_watch_active: bool = False
    business_agents_enabled: bool = False
    background_agent_count: int | None = None
    background_agent_running_count: int | None = None
    business_list_active: bool = False
    business_thread_active: bool = False
    todo_viewport_rows: int | None = None
    todo_scroll_offset: int = 0
    route_enabled: bool | None = None
    business_identity_state: str = ''
    business_work_state: str = ''
    notice_kind: str = ''

    # LLM: width 最小一列，名称字段只做展示字符串规范，不获得路径或配置控制权。
    # 函数用途: 规范渲染上下文、任务视口及后台计数，保证动画与刷新使用明确类型。
    def __post_init__(self) -> None:
        object.__setattr__(self, "width", max(1, int(self.width or 1)))
        object.__setattr__(self, "notice_kind", str(self.notice_kind or ""))
        object.__setattr__(self, "background_sync_failed", bool(self.background_sync_failed))
        object.__setattr__(self, "agent_name", str(self.agent_name or "my-agent"))
        object.__setattr__(self, "version", str(self.version or ""))
        object.__setattr__(self, "model_name", str(self.model_name or ""))
        object.__setattr__(self, "workspace", str(self.workspace or ""))
        object.__setattr__(self, "spinner_index", max(0, int(self.spinner_index or 0)))
        object.__setattr__(self, "now", max(0.0, float(self.now or 0.0)))
        object.__setattr__(
            self,
            "status_started_at",
            max(0.0, float(self.status_started_at or 0.0)),
        )
        object.__setattr__(
            self,
            "status_last_event_at",
            max(0.0, float(self.status_last_event_at or 0.0)),
        )
        object.__setattr__(self, "context_tokens", max(0, int(self.context_tokens or 0)))
        if not isinstance(self.context_usage, TuiContextUsage):
            object.__setattr__(self, "context_usage", None)
        object.__setattr__(self, "compact_count", max(0, int(self.compact_count or 0)))
        object.__setattr__(self, "output_tokens", max(0, int(self.output_tokens or 0)))
        object.__setattr__(self, "has_active_tools", bool(self.has_active_tools))
        object.__setattr__(self, "notice", str(self.notice or ""))
        object.__setattr__(self, "has_stash", bool(self.has_stash))
        object.__setattr__(self, "is_pasting", bool(self.is_pasting))
        object.__setattr__(self, "help_open", bool(self.help_open))
        object.__setattr__(self, "todos_expanded", bool(self.todos_expanded))
        if self.todo_viewport_rows is not None:
            object.__setattr__(self, "todo_viewport_rows", max(1, int(self.todo_viewport_rows)))
        object.__setattr__(self, "todo_scroll_offset", max(0, int(self.todo_scroll_offset)))
        object.__setattr__(
            self,
            "mouse_capture_enabled",
            bool(self.mouse_capture_enabled),
        )
        object.__setattr__(
            self,
            "focused_agent_run_id",
            str(self.focused_agent_run_id or "").strip(),
        )
        object.__setattr__(
            self,
            "focused_agent_name",
            str(self.focused_agent_name or "main").strip() or "main",
        )
        object.__setattr__(
            self,
            "focused_agent_status",
            str(self.focused_agent_status or "").strip().upper(),
        )
        object.__setattr__(
            self,
            "selected_agent_run_id",
            str(self.selected_agent_run_id or "").strip(),
        )
        object.__setattr__(
            self,
            "expanded_goal_id",
            str(self.expanded_goal_id or "").strip(),
        )
        object.__setattr__(
            self,
            "agent_view_depth",
            max(0, int(self.agent_view_depth or 0)),
        )
        object.__setattr__(self, "focused_agent_replaced_by", str(self.focused_agent_replaced_by or "").strip())
        object.__setattr__(self, "focused_agent_failure_label", str(self.focused_agent_failure_label or "").strip())
        object.__setattr__(self, "background_process_count", max(0, int(self.background_process_count or 0)))
        object.__setattr__(self, "background_watch_active", bool(self.background_watch_active))


# LLM: frame provider 必须复用renderer的可见活动规则；所有可见思考和前台补位行的动画时钟进入key，终态不引入周期刷新。
# 函数用途: 生成包含后台徽标和观察页的缓存键，避免进程数变化后仍显示旧帧。
def tui_render_context_key(
    snapshot: TuiViewSnapshot,
    context: TuiRenderContext,
) -> tuple[Any, ...]:
    connection_animation = (
        context.spinner_index % len(SPINNER_GLYPHS)
        if any(block.role == "connection" for block in snapshot.active_blocks)
        else None
    )
    active_thinking = tuple(
        block
        for block in snapshot.active_blocks
        if block.role == "thinking"
        and block.phase not in TERMINAL_RENDER_PHASES
    )
    # 已经有正文的思考属于真实 transcript，按 created_seq 留在对应 assistant
    # 前面；只有尚无正文的等待 spinner 固定在底部。
    visible_activity = _visible_activity_blocks(snapshot, active_thinking)
    thinking_animation = tuple(
        (block.block_id, _thinking_animation_key(block, context))
        for block in visible_activity
    )
    foreground_animation = (
        context.spinner_index % len(SPINNER_GLYPHS)
        if _foreground_activity_visible(snapshot) else None
    )
    background_animation = tuple(
        (block.block_id, _background_animation_key(block, context))
        for block in snapshot.active_blocks
        if block.role == "background"
        and block.phase not in TERMINAL_RENDER_PHASES
    )
    compact_animation = tuple(
        (
            block.block_id,
            context.spinner_index % len(SPINNER_GLYPHS),
            block.updated_seq,
        )
        for block in snapshot.active_blocks
        if block.role == "compact"
    )
    tool_input_animation = tuple(
        (block.block_id, _tool_input_animation_key(block, context))
        for block in snapshot.active_blocks
        if block.role == "tool_input"
    )
    todo_animation = (
        context.spinner_index % len(SPINNER_GLYPHS)
        if snapshot.has_active_work and any(
            block.role == "todo"
            and _todo_has_in_progress_items(block.metadata.get("items"))
            for block in snapshot.active_blocks
        )
        else None
    )
    return (
        context.width,
        context.agent_name,
        context.version,
        context.model_name,
        context.workspace,
        context.detailed_transcript,
        context.show_all,
        context.context_tokens,
        context.context_usage,
        context.model_metrics,
        context.compact_count,
        context.output_tokens,
        context.has_active_tools,
        context.notice,
        context.background_sync_failed,
        context.background_sync_observation,
        context.has_stash,
        context.is_pasting,
        context.help_open,
        context.todos_expanded,
        context.todo_viewport_rows,
        context.todo_scroll_offset,
        context.mouse_capture_enabled,
        context.focused_agent_run_id,
        context.focused_agent_name,
        context.focused_agent_status,
        context.focused_agent_replaced_by,
        context.focused_agent_failure_label,
        context.selected_agent_run_id,
        context.expanded_goal_id,
        context.agent_view_depth,
        context.background_process_count,
        context.background_watch_active,
        context.business_agents_enabled,
        context.background_agent_count,
        context.background_agent_running_count,
        context.business_list_active,
        context.business_thread_active,
        context.route_enabled,
        context.business_identity_state,
        context.business_work_state,
        connection_animation,
        thinking_animation,
        foreground_animation,
        background_animation,
        compact_animation,
        tool_input_animation,
        todo_animation,
    )


# LLM: TuiRenderFrame 分离各显示区，并以 block ID 给出正文行锚点；布局不能从正文猜位置或执行状态。
# 类用途: 返回不可变画面及阅读定位；原文行来源和内部页偏移只服务显示，不改变历史身份。
@dataclass(frozen=True)
class TuiRenderFrame:
    transcript_lines: tuple[FormattedLine, ...]
    overlay_lines: tuple[FormattedLine, ...]
    input_status_lines: tuple[FormattedLine, ...]
    todo_lines: tuple[FormattedLine, ...]
    agent_lines: tuple[FormattedLine, ...]
    footer: FormattedLine
    block_line_offsets: tuple[tuple[str, int], ...] = ()
    line_origins: tuple[tuple[str, int], ...] = ()
    detail_page_offsets: tuple[tuple[int, int, int], ...] = ()
    pending_detail_blocks: tuple[str, ...] = ()


# LLM: TuiRenderCacheStats 是只读诊断，不参与渲染决策或业务状态。
# 类用途: 暴露 block cache 命中、未命中和当前条目数，供压测验收。
@dataclass(frozen=True)
class TuiRenderCacheStats:
    hits: int
    misses: int
    entries: int


# LLM: 流式活动块（phase=delta/active thinking/compact/tool-input）每帧 seq 都变，渲染 miss 后若每次都全量
# 重渲染，万字级正文在 show_all 展开/滚动时每帧数十毫秒拖垮事件循环。短时间窗内复用
# 最近一次渲染，增量 0.15s 后自然追上，稳定块不受影响。
# 函数用途: 判断 block 是否处于逐帧更新的流式活动状态。
_LIVE_BLOCK_RENDER_THROTTLE_SECONDS = 0.15


def _is_live_stream_block(block: TuiBlock) -> bool:
    if block.phase == "delta":
        return True
    return block.role in {"thinking", "compact", "tool_input"} and block.phase not in TERMINAL_RENDER_PHASES


# LLM: 字符记账只需要量级正确：按 fragment 可见文本长度求和，不含样式与对象开销；
# 目的是给渲染缓存一个可验证的上界，不是精确内存统计，也不参与任何业务判定。
# 函数用途: 估算一个 block 渲染结果占用的字符量。
def _rendered_char_count(lines: tuple[FormattedLine, ...]) -> int:
    return sum(len(str(fragment[1])) for line in lines for fragment in line)


# LLM: 每个context只保留一份前缀，至多四份共用字符和已缓存块预算；chars只计已接受行。
# 类用途: 保存稳定布局及其字符记账，允许模式切换复用和有序尾部扩展。
@dataclass(frozen=True)
class _StableBlockPrefix:
    source: tuple[TuiBlock, ...]
    context_key: tuple[Any, ...]
    blocks: tuple[TuiBlock, ...]
    sort_keys: tuple[tuple[int, int, str], ...]
    lines: SafeFormattedLines
    offsets: tuple[tuple[str, int], ...]
    line_ends: tuple[int, ...]
    offset_ends: tuple[int, ...]
    chars: int = 0


# LLM: 仅列出稳定排版使用的显示输入；活动动画不进入稳定前缀键，动态块仍沿原刷新路径。
# 函数用途: 为普通/详情模式和宽度、品牌生成独立布局键。
def _stable_prefix_context_key(context: TuiRenderContext) -> tuple[Any, ...]:
    return (context.width, context.detailed_transcript, context.show_all,
            context.agent_name, context.version, context.model_name, context.workspace)


# LLM: 块 LRU 与稳定前缀都只缓存显示值，前缀按相同字符预算有界，任何正文/模式/顺序变化均失效。
# 类用途: 复用已净化块与历史布局，减少每帧遍历，同时保留活动内容和插话顺序。
class TuiBlockRenderCache:
    # LLM: block LRU与全部稳定前缀分别受条数/字符总预算限制；前缀另限四context，不改持久历史。
    # 函数用途: 初始化支持普通/详情布局共存的有界渲染缓存。
    def __init__(self, *, max_entries: int = 20_000, max_chars: int = 24_000_000) -> None:
        self.max_entries = max(1, int(max_entries or 1))
        self.max_chars = max(1, int(max_chars or 1))
        self._entries: OrderedDict[tuple[Any, ...], tuple[FormattedLine, ...]] = OrderedDict()
        self._entry_chars: dict[tuple[Any, ...], int] = {}
        self._chars = 0
        self._hits = 0
        self._misses = 0
        self._live_last_key: dict[str, tuple[Any, ...]] = {}
        self._live_last_at: dict[str, float] = {}
        self._stable_prefix: _StableBlockPrefix | None = None
        self._stable_prefixes: OrderedDict[tuple[Any, ...], _StableBlockPrefix] = OrderedDict()
        self._retained_stable_blocks: tuple[TuiBlock, ...] | None = None

    def retain_snapshot(self, snapshot: TuiViewSnapshot) -> None:
        """稳定窗口换代才回收离场块，活动增量帧保持常数开销。"""
        if snapshot.stable_blocks is self._retained_stable_blocks:
            return
        retained = (*snapshot.stable_blocks, *snapshot.active_blocks)
        retained_ids = {block.block_id for block in retained}
        versions = {(block.block_id, block.updated_seq, block.phase) for block in retained}
        for key in tuple(self._entries):
            if key[:3] not in versions:
                self._drop_entry(key)
        # 其它宽度/模式的前缀也会强持source及已排版正文；离场或换版时一并释放。
        # 有序追加仍保留原前缀，Ctrl+O和宽度切换继续复用当前窗口的布局。
        identities = {id(block) for block in snapshot.stable_blocks}
        for context_key, prefix in tuple(self._stable_prefixes.items()):
            if any(id(block) not in identities for block in prefix.source):
                del self._stable_prefixes[context_key]
        if not any(self._stable_prefix is prefix for prefix in self._stable_prefixes.values()):
            self._stable_prefix = None
        for identity in tuple(self._live_last_key):
            if identity not in retained_ids:
                self._live_last_key.pop(identity, None)
                self._live_last_at.pop(identity, None)
        self._retained_stable_blocks = snapshot.stable_blocks

    # LLM: 缓存只保存已净化的不可变行，安全出口按类型复用；键仍绑定 block 版本、宽度和显示模式。
    # 函数用途: 返回已检查的缓存行；新版本才重新排版和过滤终端字符，稳定历史不随动画重扫。
    def render(self, block: TuiBlock, context: TuiRenderContext) -> tuple[FormattedLine, ...]:
        key = _block_cache_key(block, context)
        cached = self._entries.get(key)
        if cached is not None:
            self._entries.move_to_end(key)
            self._hits += 1
            return cached
        if context.now is not None and _is_live_stream_block(block):
            last_key = self._live_last_key.get(block.block_id)
            if (last_key is not None and last_key[2:6] == key[2:6]
                    and 0 <= context.now - self._live_last_at[block.block_id] < _LIVE_BLOCK_RENDER_THROTTLE_SECONDS):
                stale = self._entries.get(last_key)
                if stale is not None:
                    # 复用最近一次渲染：流式增量不逐帧全量重渲染（万字块展开时避免卡死）。
                    return stale
        rendered = SafeFormattedLines(_render_block(block, context))
        if _is_live_stream_block(block):
            previous_key = self._live_last_key.get(block.block_id)
            if previous_key is not None and previous_key != key:
                # 同一活动块只保留最新渲染版本：旧版本除了占内存没有其它读取方。
                self._drop_entry(previous_key)
            self._live_last_key[block.block_id] = key
            self._live_last_at[block.block_id] = context.now
        self._entries[key] = rendered
        self._entries.move_to_end(key)
        self._entry_chars[key] = _rendered_char_count(rendered)
        self._chars += self._entry_chars[key]
        self._misses += 1
        while self._entries and (
            len(self._entries) > self.max_entries or self._chars > self.max_chars
        ):
            self._drop_entry(next(iter(self._entries)))
        return rendered

    # LLM: source身份相同直接复用同context布局；有序追加只处理尾部，其余变化冷建；保留旧单槽别名并按四context LRU淘汰。
    # 函数用途: 在Ctrl+O切换时复用两模式前缀，避免历史布局反复重建。
    def stable_prefix(self, blocks: tuple[TuiBlock, ...], context: TuiRenderContext) -> _StableBlockPrefix:
        key = _stable_prefix_context_key(context)
        previous = self._stable_prefixes.get(key)
        if previous is not None and previous.source is blocks and previous.context_key == key:
            self._stable_prefixes.move_to_end(key)
            self._stable_prefix = previous
            return previous
        prefix = self._extend_stable_prefix(previous, blocks, context) if previous is not None else None
        if prefix is None:
            ordered = tuple(sorted(blocks, key=_block_sort_key))
            prefix = self._build_stable_prefix(blocks, context, ordered, tuple(map(_block_sort_key, ordered)))
        self._stable_prefixes[key] = prefix
        self._stable_prefixes.move_to_end(key)
        # 只读取至多四份前缀的既有计数；不为宽度/详情切换重复保留四倍布局正文。
        while (len(self._stable_prefixes) > 4
               or sum(item.chars for item in self._stable_prefixes.values()) > self.max_chars
               or sum(len(item.line_ends) for item in self._stable_prefixes.values()) > self.max_entries):
            self._stable_prefixes.popitem(last=False)
        self._stable_prefix = prefix
        return prefix

    # LLM: 仅完整、同context且原source未变的前缀可扩展；早插/旧块变化/预算或动态截断必须退回完整排序。
    # 函数用途: 只排序新增尾部并沿原预算和动态屏障规则延伸布局。
    def _extend_stable_prefix(self, previous: _StableBlockPrefix, blocks: tuple[TuiBlock, ...], context: TuiRenderContext) -> _StableBlockPrefix | None:
        size = len(previous.source)
        if (previous.context_key != _stable_prefix_context_key(context) or not 0 < size < len(blocks)
                or len(previous.line_ends) != len(previous.blocks) or blocks[:size] != previous.source):
            return None
        added = tuple(sorted(blocks[size:], key=_block_sort_key))
        added_keys = tuple(map(_block_sort_key, added))
        if previous.sort_keys and added_keys[0] < previous.sort_keys[-1]:
            return None
        return self._build_stable_prefix(blocks, context, previous.blocks + added,
                                         previous.sort_keys + added_keys, previous)

    # LLM: 冷建与增量共用原停止/追加规则；旧chars和边界直接复用，不重读被block LRU淘汰的旧条目或旧排序键。
    # 函数用途: 从空布局或完整旧布局追加静态块，生成行、锚点与有界字符记账。
    def _build_stable_prefix(
        self, blocks: tuple[TuiBlock, ...], context: TuiRenderContext,
        ordered: tuple[TuiBlock, ...], sort_keys: tuple[tuple[int, int, str], ...],
        previous: _StableBlockPrefix | None = None,
    ) -> _StableBlockPrefix:
        lines = list(previous.lines) if previous is not None else []
        offsets = list(previous.offsets) if previous is not None else []
        line_ends = list(previous.line_ends) if previous is not None else []
        offset_ends = list(previous.offset_ends) if previous is not None else []
        chars = previous.chars if previous is not None else 0
        start = len(previous.blocks) if previous is not None else 0
        for block in ordered[start:]:
            if block.role in {"connection", "todo"} or _is_live_stream_block(block) or (
                block.role == "background" and block.phase not in TERMINAL_RENDER_PHASES
            ):
                break
            rendered = self.render(block, context)
            rendered_chars = _rendered_char_count(rendered)
            if chars + rendered_chars > self.max_chars or len(line_ends) >= self.max_entries:
                break
            chars += rendered_chars
            _append_block(lines, rendered)
            if rendered:
                offsets.append((block.block_id, len(lines) - len(rendered)))
            line_ends.append(len(lines))
            offset_ends.append(len(offsets))
        return _StableBlockPrefix(blocks, _stable_prefix_context_key(context), ordered, sort_keys,
                                  SafeFormattedLines(lines), tuple(offsets), tuple(line_ends), tuple(offset_ends), chars)

    # LLM: 淘汰与显式丢弃共用同一条记账路径，字符预算不能因漏减而失真。
    # 函数用途: 移除一个缓存条目并同步字符记账。
    def _drop_entry(self, key: tuple[Any, ...]) -> None:
        if self._entries.pop(key, None) is None:
            return
        self._chars -= self._entry_chars.pop(key, 0)
        block_id = key[0]
        if self._live_last_key.get(block_id) == key:
            del self._live_last_key[block_id]
            self._live_last_at.pop(block_id, None)
        if self._chars < 0:
            self._chars = 0

    # LLM: stats 只读取计数，调用方不能取得内部 OrderedDict 后篡改缓存。
    # 函数用途: 返回当前缓存诊断快照。
    def stats(self) -> TuiRenderCacheStats:
        return TuiRenderCacheStats(self._hits, self._misses, len(self._entries))

# LLM: 仍按typed顺序合流与动态规则刷新；没有变化尾部时保留安全前缀行组身份，让搜索重绘复用匹配，不跳过净化。
# 主活动从规范background块或typed前台状态的纯展示补位行置于消息末尾；不将补位写进历史。
# 函数用途: 复用稳定布局并渲染真实变化尾部，原前台活动补位只影响显示。
def render_tui_snapshot(
    snapshot: TuiViewSnapshot,
    context: TuiRenderContext,
    *,
    cache: TuiBlockRenderCache | None = None,
) -> TuiRenderFrame:
    if cache is not None:
        cache.retain_snapshot(snapshot)
    lines: list[FormattedLine] = []
    offsets: list[tuple[str, int]] = []
    active_thinking = tuple(
        block
        for block in snapshot.active_blocks
        if block.role == "thinking"
        and block.phase not in TERMINAL_RENDER_PHASES
    )
    active_activity = tuple(
        block for block in active_thinking if not (block.text or block.detail)
    )
    suppress_all_thinking = bool(snapshot.permission) or any(
        block.role in {"compact", "tool_input"} for block in snapshot.active_blocks
    )
    fixed_thinking = active_thinking if suppress_all_thinking else active_activity
    fixed_background_ids = {
        block.block_id
        for block in snapshot.active_blocks
        if block.role == "background"
        and block.phase not in TERMINAL_RENDER_PHASES
    }
    fixed_todo_ids = {
        block.block_id
        for block in snapshot.active_blocks
        if block.role == "todo"
    }
    active_activity_ids = {
        block.block_id for block in fixed_thinking
    } | fixed_background_ids | fixed_todo_ids
    visible_activity = _visible_activity_blocks(snapshot, active_activity)
    active = tuple(block for block in snapshot.active_blocks if block.block_id not in active_activity_ids)
    prefix_lines, prefix_offsets, remaining = _stable_render_prefix(snapshot.stable_blocks, active, context, cache)
    blocks = sorted((*remaining, *active), key=_block_sort_key)
    for block in blocks:
        rendered = cache.render(block, context) if cache is not None else _render_block(block, context)
        _append_block(lines, rendered)
        if rendered:
            offsets.append((block.block_id, len(lines) - len(rendered)))
    for block in visible_activity:
        rendered = cache.render(block, context) if cache is not None else _render_block(block, context)
        _append_block(lines, rendered)
    if _foreground_activity_visible(snapshot):
        _append_block(lines, _render_foreground_activity(snapshot, context))
    background = next(
        (
            block
            for block in snapshot.active_blocks
            if block.role == "background"
            and block.phase not in TERMINAL_RENDER_PHASES
        ),
        None,
    )
    if background is not None:
        rendered = (
            cache.render(background, context)
            if cache is not None
            else _render_block(background, context)
        )
        _append_block(lines, rendered)
    overlay = _render_permission(snapshot.permission, context) if snapshot.permission else ()
    separator = ((),) if prefix_lines and lines and fragments_text(prefix_lines[-1]) else ()
    start = len(prefix_lines) + len(separator)
    return sanitize_tui_render_frame(
        TuiRenderFrame(
            SafeFormattedLines.join((prefix_lines, separator, lines)) if lines else prefix_lines,
            tuple(overlay),
            _render_input_status(snapshot, context),
            _render_fixed_todo(snapshot, context),
            _render_fixed_agent_panel(snapshot, context),
            _render_footer(snapshot, context),
            block_line_offsets=prefix_offsets + tuple((identity, start + offset) for identity, offset in offsets),
        )
    )


# LLM: 稳定与活动块共用完全相同的排序键，不能由正文、角色名称或缓存位置决定消息顺序。
# 函数用途: 返回事件账给定的正文顺序。
def _block_sort_key(block: TuiBlock) -> tuple[int, int, str]:
    return block.created_seq, block.updated_seq, block.block_id


# LLM: 只复用早于最早活动块的静态前缀；新插话、历史重排、相同块替换和宽度变化都沿真实排序重新计算。
# 函数用途: 取出无需逐帧重做的旧正文与锚点，余下块仍由常规 renderer 处理。
def _stable_render_prefix(
    stable: tuple[TuiBlock, ...],
    active: tuple[TuiBlock, ...],
    context: TuiRenderContext,
    cache: TuiBlockRenderCache | None,
):
    if cache is None:
        return SafeFormattedLines(()), (), stable
    prefix = cache.stable_prefix(stable, context)
    count = len(prefix.line_ends)
    if active:
        count = min(count, bisect_left(prefix.sort_keys, min(map(_block_sort_key, active))))
    line_end = prefix.line_ends[count - 1] if count else 0
    offset_end = prefix.offset_ends[count - 1] if count else 0
    lines = prefix.lines if count == len(prefix.line_ends) else prefix.lines[:line_end]
    return lines, prefix.offsets[:offset_end], prefix.blocks[count:]


# LLM: This is the final TUI display-security chokepoint. It must preserve style and mouse
# handlers byte-for-byte while removing terminal controls from every visible text fragment.
# Checked immutable line groups pass through by identity; new decorator groups must still be checked.
# 函数用途: 在画面交给 prompt_toolkit 前统一净化 transcript、覆盖层、输入状态、Todo、代理面板和 footer，确保
# provider、工具、路径和搜索内容都不能向宿主终端注入控制序列。
def sanitize_tui_render_frame(frame: TuiRenderFrame) -> TuiRenderFrame:
    return replace(
        frame,
        transcript_lines=SafeFormattedLines(frame.transcript_lines),
        overlay_lines=tuple(_sanitize_formatted_line(line) for line in frame.overlay_lines),
        input_status_lines=tuple(
            _sanitize_formatted_line(line) for line in frame.input_status_lines
        ),
        todo_lines=tuple(_sanitize_formatted_line(line) for line in frame.todo_lines),
        agent_lines=tuple(_sanitize_formatted_line(line) for line in frame.agent_lines),
        footer=_sanitize_formatted_line(frame.footer),
    )


# LLM: prompt_toolkit fragments may carry a mouse handler after style/text. Keep every tail
# element unchanged; only the visible text field is untrusted terminal data.
# 函数用途: 净化一行所有可见文字；不可变安全行直接复用，样式和点击处理器保持原样。
def _sanitize_formatted_line(line: FormattedLine) -> FormattedLine:
    return SafeFormattedLine(line)


# LLM: 空等待动画遇到可见正文即隐藏，已有思考正文仍按原位置显示；renderer和整帧缓存共用这个可见规则。
# 函数用途: 选择本帧真正可见的思考块，非空思考也必须保留动画缓存时钟。
def _visible_activity_blocks(
    snapshot: TuiViewSnapshot,
    activity_blocks: tuple[TuiBlock, ...],
) -> tuple[TuiBlock, ...]:
    if snapshot.permission is not None:
        return ()
    if any(block.role == "compact" for block in snapshot.active_blocks):
        return ()
    if any(block.role == "tool_input" for block in snapshot.active_blocks):
        return ()
    has_visible_assistant_stream = any(
        block.role == "assistant"
        and block.phase not in TERMINAL_RENDER_PHASES
        and bool(block.text or block.detail)
        for block in snapshot.active_blocks
    )
    return tuple(block for block in activity_blocks if block.role == "thinking"
                 and (not has_visible_assistant_stream or bool(block.text or block.detail)))


# LLM: 只读原typed turn phase及已有块可见性；不从正文语义、工具结果或队列推断执行状态，也不创建第二活动权威。
# 函数用途: 回合仍运行但工具或思考已收口时补位，已有审批、压缩、参数、正文或后台活动则去重。
def _foreground_activity_visible(snapshot: TuiViewSnapshot) -> bool:
    if snapshot.status.phase not in {"running", "interrupting"} or snapshot.permission is not None:
        return False
    for block in snapshot.active_blocks:
        if block.phase in TERMINAL_RENDER_PHASES:
            continue
        if block.role in {"connection", "thinking", "compact", "tool_input", "background"}:
            return False
        if block.role == "assistant" and (block.text or block.detail):
            return False
    return True


# LLM: 此行只投影原turn状态，不进入store、历史或模型；glyph时钟与frame key同周期，单行按原显示列宽裁剪，最窄仍保glyph。
# 函数用途: 在消息末尾显示前台正在处理或中断，填补相邻工具和模型展示事件之间的空窗。
def _render_foreground_activity(snapshot: TuiViewSnapshot, context: TuiRenderContext) -> tuple[FormattedLine, ...]:
    label = "正在中断…" if snapshot.status.phase == "interrupting" else "处理中…"
    glyph = SPINNER_GLYPHS[context.spinner_index % len(SPINNER_GLYPHS)]
    prefix = glyph + (" " if context.width > 1 else "")
    label = _truncate_text(label, max(0, context.width - display_width_text(prefix)))
    return ((("class:tui-spinner-highlight", prefix), ("class:tui-thinking", label)),)


# LLM: 计时直接使用会话层formatter和冻结元数据；非法/缺失时标整块略过，不补now或加载CLI时钟。
# 函数用途: 为领域计时行使用次要色，保留各类正文的原渲染入口。
def _render_block(block: TuiBlock, context: TuiRenderContext) -> tuple[FormattedLine, ...]:
    if block.metadata.get("source_kind") == "turn_timing":
        from ...agent.conversation.turn_timing import render_turn_timing

        display = block.metadata.get("display")
        text = render_turn_timing(display) if isinstance(display, dict) else ""
        if not text:
            return ()
        return ((('class:tui-muted', _fit_text(text, context.width, "left").rstrip()),),)
    if block.kind == "session_started":
        return _render_welcome(block, context)
    if block.role == "connection":
        return _render_connection(block, context)
    if block.role == "background":
        return _render_background_activity(block, context)
    if block.role == "user":
        return _render_user(block, context)
    if block.role == "assistant":
        return _render_assistant(block, context)
    if block.role == "thinking":
        return _render_thinking(block, context)
    if block.role == "compact":
        return _render_compact_progress(block, context)
    if block.role == "tool_input":
        return _render_tool_input_progress(block, context)
    if block.role == "tool":
        return _render_tool(block, context)
    if block.role == "todo":
        return _render_todo(block, context)
    if block.kind == "interrupt_notice":
        return _render_interrupt_notice(block, context)
    return _render_system(block, context)


# LLM: connection spinner 的正文来自 typed readiness block，动画帧只控制 glyph；它不能假定 provider 已可用。
# 函数用途: 显示启动期间真实 Gateway 探活状态。
def _render_connection(
    block: TuiBlock,
    context: TuiRenderContext,
) -> tuple[FormattedLine, ...]:
    glyph = SPINNER_GLYPHS[context.spinner_index % len(SPINNER_GLYPHS)]
    label = block.text or "Connecting to Gateway"
    return ((
        ("class:tui-spinner", glyph + " "),
        ("class:tui-spinner", label + "…"),
    ),)


# LLM: 原主活动仍来自规范快照；明确 background_watch 展示投影独立排版并净化日志，不反推执行状态。
# 函数用途: 渲染消息尾部活动或后台只读观察页，保留原状态与日志安全出口。
def _render_background_activity(
    block: TuiBlock,
    context: TuiRenderContext,
) -> tuple[FormattedLine, ...]:
    if block.metadata.get('source_kind') in {'business_agents', 'business_execution'}:
        display = block.metadata.get('display') or {}
        return tuple(line for text in display.get('lines', ())
                     for line in wrap_fragments((('class:tui-muted', sanitize_terminal_text(str(text))),), width=context.width))
    if block.metadata.get("source_kind") == "background_watch":
        from ...agent.conversation.background_process_view import background_watch_text

        display = block.metadata.get("display") or {}
        texts = background_watch_text(display.get("rows", ()), str(display.get("selected") or ""), active_count=display.get("active_count"))
        return tuple(line for text in texts for line in wrap_fragments((("class:tui-muted", sanitize_terminal_text(text)),), width=context.width))
    main_activity = (
        dict(block.metadata.get("main_activity"))
        if isinstance(block.metadata.get("main_activity"), dict)
        else {}
    )
    active_task_count = max(0, _safe_render_int(block.metadata.get("active_task_count")))
    if not context.focused_agent_run_id and active_task_count <= 0:
        return ()
    # 面板的首次出现时间可能跨越多个普通回合；终端交互 也只用当前
    # query 的 loadingStartTime。主行缺少结构化任务起点时宁可显示 0:00。
    started_at = float(main_activity.get("started_at") or 0.0)
    rows = _subagent_activity_rows(block.metadata.get("subagents"))
    main_phase = str(main_activity.get("phase") or "").strip().lower()
    derived_label = _main_agent_activity_label(rows)
    main_label = str(main_activity.get("activity") or "").strip() or derived_label
    if main_phase in {"", "waiting", "finalizing"} and _active_subagent_count(rows):
        main_label = derived_label
    focused_status = context.focused_agent_status
    ended_at = _safe_render_float(main_activity.get("ended_at"))
    focused_terminal = bool(
        context.focused_agent_run_id
        and (focused_status in SUBAGENT_ENDED_STATUSES or ended_at > 0)
    )
    elapsed_end = ended_at if focused_terminal and ended_at > 0 else context.now
    elapsed = max(0, int(elapsed_end - started_at)) if started_at and elapsed_end else 0
    main_style = (
        "class:tui-error"
        if main_phase == "failed" or focused_status in {"FAILED", "TIMEOUT", "CHANNEL_ERROR"}
        else "class:tui-subagent-done"
        if focused_status == "DONE"
        else "class:tui-subagent-running"
    )
    if context.background_sync_failed:
        prefix = (
            ("class:tui-context-warning", "! 状态未同步"),
            ("class:tui-muted", f" · {context.focused_agent_name} · 上次"),
        )
    elif focused_terminal:
        terminal_icon, terminal_label, terminal_style = _subagent_status_display(
            focused_status, lifecycle_phase="terminal", failure_label=context.focused_agent_failure_label,
        )
        terminal_label = _with_replacement_marker(terminal_label, context.focused_agent_replaced_by)
        prefix = (
            (terminal_style, f"{terminal_icon} "),
            ("class:tui-strong", context.focused_agent_name),
            (terminal_style, f" · {terminal_label}"),
        )
    elif main_phase == "waiting_permission":
        prefix = (
            ("class:tui-context-warning", "◌ 等待审批"),
            ("class:tui-muted", f" · {context.focused_agent_name if context.focused_agent_run_id else 'main'}"),
        )
    else:
        glyph = SPINNER_GLYPHS[context.spinner_index % len(SPINNER_GLYPHS)]
        prefix = (
            (main_style, f"{glyph} "),
            ("class:tui-strong", "Working"),
            (
                "class:tui-muted",
                f" · {context.focused_agent_name if context.focused_agent_run_id else 'main'}",
            ),
        )
    suffix: tuple[Fragment, ...] = (
        ("class:tui-muted", f" · {_format_activity_duration(elapsed)}"),
    )
    label = sanitize_terminal_text(" ".join(main_label.split()))
    label_width = max(
        0,
        context.width
        - display_width_fragments(prefix)
        - display_width_fragments(suffix)
        - (3 if label else 0),
    )
    fragments = list(prefix)
    if label and label_width > 0:
        fragments.append(
            ("class:tui-muted", f" · {_truncate_text(label, label_width)}")
        )
    fragments.extend(suffix)
    return (_truncate_formatted_line(tuple(fragments), context.width),)


# LLM: Exact Goal projections precede direct-child rows in 终端交互's
# coordinator region below the composer. The bounded viewport must always
# include the exact navigation id selected by the input layer so highlight and
# Enter target cannot diverge; neither row kind gains lifecycle authority here.
# 函数用途: 在输入框下方绘制 Goal 和直属子代理，并让方向键选中的项目始终留在八行可见窗口内。
def _render_subagent_panel(
    block: TuiBlock,
    context: TuiRenderContext,
) -> tuple[FormattedLine, ...]:
    goals = _goal_activity_rows(block.metadata.get("goals"))
    rows = _subagent_activity_rows(block.metadata.get("subagents"))
    hidden = max(0, int(block.metadata.get("hidden_subagent_count") or 0))
    lines: list[FormattedLine] = []
    entries = [
        {**goal, "_panel_kind": "goal", "_selection_id": _goal_selection_id(goal)}
        for goal in goals
    ]
    entries.extend(
        {**row, "_panel_kind": "subagent", "_selection_id": str(row.get("run_id") or "")}
        for row in rows
    )
    visible_entries = _visible_agent_activity_entries(
        entries,
        selected_id=context.selected_agent_run_id,
        limit=8,
    )
    for entry in visible_entries:
        if entry.get("_panel_kind") == "goal":
            lines.extend(_render_goal_activity_row(entry, context))
        else:
            lines.extend(_render_subagent_activity_row(entry, context))
    hidden += max(0, len(entries) - len(visible_entries))
    if hidden:
        hidden_label = (
            f"还有 {hidden} 项未展开"
            if goals
            else f"还有 {hidden} 个子代理未展开"
        )
        lines.extend(
            wrap_fragments(
                (("class:tui-muted", hidden_label),),
                width=context.width,
                first_prefix=(("class:tui-muted", "    … "),),
                continuation_prefix=(("class:tui-muted", "      "),),
            )
        )
    return tuple(lines)


# LLM: This is a pure presentation window over the canonical Goal-then-child
# roster. Goal and run ids already occupy disjoint namespaces upstream.
# It never changes selection or run order; when selection falls past the first
# page, only the minimum leading rows are displaced to reveal that exact item.
# 函数用途: 裁出固定行数的 Goal/子代理窗口，避免游标已经移到隐藏项而屏幕仍停在前几项。
def _visible_agent_activity_entries(
    entries: list[dict[str, object]],
    *,
    selected_id: str,
    limit: int,
) -> list[dict[str, object]]:
    visible_limit = max(1, int(limit or 1))
    if len(entries) <= visible_limit:
        return entries
    selected = str(selected_id or "").strip()
    selected_index = next(
        (
            index
            for index, entry in enumerate(entries)
            if str(entry.get("_selection_id") or "").strip() == selected
        ),
        -1,
    )
    start = (
        max(0, min(selected_index - visible_limit + 1, len(entries) - visible_limit))
        if selected_index >= visible_limit
        else 0
    )
    return entries[start : start + visible_limit]


# LLM: Goal metadata already passed two scalar whitelists; this final bounded
# shape check keeps malformed replay input out of the fixed panel.
# 函数用途: 从 Working block 中安全取出可选择的 Goal 展示行。
def _goal_activity_rows(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list | tuple):
        return []
    return [
        dict(item)
        for item in value[:16]
        if isinstance(item, dict) and str(item.get("goal_id") or "").strip()
    ]


# LLM: The display namespace must match TuiAgentNavigationState exactly; it is
# not accepted by any Gateway command or child endpoint.
# 函数用途: 为 Goal 行生成只供界面选择使用的稳定 ID。
def _goal_selection_id(row: dict[str, object]) -> str:
    return f"goal:{str(row.get('goal_id') or '').strip()}"


# LLM: Goal status, usage and objective are projections of exact ThreadGoal
# fields. Rendering never parses the objective or changes Goal lifecycle.
# 函数用途: 绘制固定 Goal 状态行；选中并回车后在原位展开完整目标与用量。
def _render_goal_activity_row(
    row: dict[str, object],
    context: TuiRenderContext,
) -> tuple[FormattedLine, ...]:
    status = str(row.get("status") or "").strip().lower()
    icon, label, style = _goal_status_display(status, context)
    selection_id = _goal_selection_id(row)
    selected = selection_id == context.selected_agent_run_id
    expanded = selection_id == context.expanded_goal_id
    name = sanitize_terminal_text(str(row.get("name") or "").strip()) or "持续目标"
    objective = sanitize_terminal_text(" ".join(str(row.get("objective") or "").split()))
    elapsed = max(0, _safe_render_int(row.get("time_used_seconds")))
    tokens_used = max(0, _safe_render_int(row.get("tokens_used")))
    token_budget = max(0, _safe_render_int(row.get("token_budget")))
    suffix: list[Fragment] = [
        ("class:tui-muted", f" · {_format_activity_duration(elapsed)}"),
    ]
    if token_budget > 0:
        suffix.append(
            (
                "class:tui-muted",
                " · "
                f"{_format_compact_number(tokens_used)}/{_format_compact_number(token_budget)} tokens",
            )
        )
    row_prefix = "› " if selected else "  "
    fixed: tuple[Fragment, ...] = (
        ("class:tui-agent-selected" if selected else "class:tui-muted", row_prefix),
        (style, f"{icon} Goal "),
        ("class:tui-agent-selected" if selected else "class:tui-strong", name),
        (style, f" · {label}"),
        *suffix,
    )
    objective_width = max(0, context.width - display_width_fragments(fixed) - 3)
    fragments: list[Fragment] = [
        ("class:tui-agent-selected" if selected else "class:tui-muted", row_prefix),
        (style, f"{icon} Goal "),
        ("class:tui-agent-selected" if selected else "class:tui-strong", name),
        (style, f" · {label}"),
    ]
    if objective and objective_width > 0:
        fragments.append(("class:tui-muted", f" · {_truncate_text(objective, objective_width)}"))
    fragments.extend(suffix)
    lines: list[FormattedLine] = [
        _truncate_formatted_line(tuple(fragments), context.width)
    ]
    if expanded:
        lines.extend(_render_goal_activity_detail(row, context))
    return tuple(lines)


# LLM: Expanded Goal detail remains a read-only rendering of the selected exact
# row and never exposes internal task ids, paths, policies, or wake records.
# 函数用途: 在 Goal 行下展开完整目标、状态、用量和可用控制命令提示。
def _render_goal_activity_detail(
    row: dict[str, object],
    context: TuiRenderContext,
) -> tuple[FormattedLine, ...]:
    objective = sanitize_terminal_text(str(row.get("objective") or "").strip())
    status = str(row.get("status") or "").strip().lower()
    _icon, label, _style = _goal_status_display(status, context)
    elapsed = max(0, _safe_render_int(row.get("time_used_seconds")))
    tokens_used = max(0, _safe_render_int(row.get("tokens_used")))
    token_budget = max(0, _safe_render_int(row.get("token_budget")))
    duration_seconds = max(0, _safe_render_int(row.get("duration_seconds")))
    usage = f"状态：{label} · 已运行 {_format_activity_duration(elapsed)}"
    if tokens_used or token_budget:
        usage += f" · token {_format_compact_number(tokens_used)}"
        if token_budget:
            usage += f"/{_format_compact_number(token_budget)}"
    if duration_seconds:
        usage += f" · 时限 {_format_activity_duration(duration_seconds)}"
    lines: list[FormattedLine] = []
    lines.extend(
        wrap_fragments(
            (("class:tui-muted", objective or "（目标内容为空）"),),
            width=context.width,
            first_prefix=(("class:tui-muted", "    目标："),),
            continuation_prefix=(("class:tui-muted", "          "),),
        )
    )
    lines.extend(
        wrap_fragments(
            (("class:tui-muted", usage),),
            width=context.width,
            first_prefix=(("class:tui-muted", "    "),),
            continuation_prefix=(("class:tui-muted", "    "),),
        )
    )
    lines.extend(
        wrap_fragments(
            (("class:tui-muted", "/goal pause · /goal resume · /goal clear"),),
            width=context.width,
            first_prefix=(("class:tui-muted", "    控制："),),
            continuation_prefix=(("class:tui-muted", "          "),),
        )
    )
    return tuple(lines)


# LLM: Goal status styles are a pure mapping of the closed ThreadGoal enum.
# Unknown values stay visibly unknown and never acquire active semantics.
# 函数用途: 把 Goal 结构化状态映射为图标、中文标签和颜色。
def _goal_status_display(
    status: str,
    context: TuiRenderContext,
) -> tuple[str, str, str]:
    normalized = str(status or "").strip().lower()
    if normalized == "active":
        return (
            SPINNER_GLYPHS[context.spinner_index % len(SPINNER_GLYPHS)],
            "进行中",
            "class:tui-subagent-running",
        )
    if normalized == "paused":
        return "Ⅱ", "已暂停", "class:tui-subagent-pending"
    if normalized == "blocked":
        return "!", "受阻", "class:tui-subagent-blocked"
    if normalized == "usage_limited":
        return "!", "额度受限", "class:tui-subagent-blocked"
    if normalized == "budget_limited":
        return "!", "预算已到", "class:tui-subagent-blocked"
    if normalized == "complete":
        return "✓", "已完成", "class:tui-subagent-done"
    return "?", "状态未知", "class:tui-muted"


# LLM: Rows are already whitelisted by runtime/reducer; this final shape check
# prevents malformed replay metadata from reaching the row renderer.
# 函数用途: 从 Working block 中安全取出直属子代理展示行。
def _subagent_activity_rows(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list | tuple):
        return []
    return [dict(item) for item in value[:64] if isinstance(item, dict)]


# LLM: This label is a view-only consequence of exact child statuses. It does
# not decide whether the main turn may close or whether a child is acceptable.
# 函数用途: 根据直属子代理状态说明主代理当前是在等待下级还是整理结果。
def _main_agent_activity_label(rows: list[dict[str, object]]) -> str:
    if not rows:
        return "运行中"
    running = _active_subagent_count(rows)
    if running:
        return f"等待 {running} 个子代理"
    return "整理结果中"


# LLM: Active child count reads canonical status only and exists solely to
# avoid showing a completed model-turn label while descendants still run.
# 函数用途: 统计代理面板里尚未结束的直属子代理数。
def _active_subagent_count(rows: list[dict[str, object]]) -> int:
    # 相同run在重复投影中只计一次；结束证明优先于残留活动阶段。
    return len({str(row.get("run_id") or "") for row in rows
        if str(row.get("run_id") or "")
        and str(row.get("status") or "").strip().upper() in {"PLANNING", "PENDING", "RUNNING", "PAUSED"}
        and str(row.get("status") or "").strip().upper() not in SUBAGENT_ENDED_STATUSES
        and str(row.get("lifecycle_phase") or "").strip().lower() != "terminal"
        and _safe_render_float(row.get("ended_at")) <= 0})


# LLM: A child row mirrors 终端交互's width budgeting: canonical status and
# numeric suffixes are reserved first, then one bounded task description is
# truncated into the remaining columns. Attempts include normal child wakes and
# process resumes, so they do not prove failures and must not become retry counts.
# 函数用途: 显示子代理状态、职责、耗时和上下文；没有本代快照显示破折号，正常续作不标为失败重试。
def _render_subagent_activity_row(
    row: dict[str, object],
    context: TuiRenderContext,
) -> tuple[FormattedLine, ...]:
    status = str(row.get("status") or "").strip().upper()
    lifecycle_phase = str(row.get("lifecycle_phase") or "").strip().lower()
    if status in SUBAGENT_ENDED_STATUSES or _safe_render_float(row.get("ended_at")) > 0:
        lifecycle_phase = "terminal"
    icon, label, style = _subagent_status_display(
        status,
        lifecycle_phase=lifecycle_phase,
        failure_label=str(row.get("failure_label") or "").strip(),
    )
    label = _with_replacement_marker(label, row.get("replaced_by_run_id"))
    if lifecycle_phase in {
        "starting",
        "waiting_first_event",
        "waiting_descendants",
        "running",
    }:
        icon = SPINNER_GLYPHS[context.spinner_index % len(SPINNER_GLYPHS)]
    raw_name = sanitize_terminal_text(
        str(row.get("name") or row.get("role") or "subagent").strip() or "subagent"
    )
    description = sanitize_terminal_text(
        " ".join(str(row.get("description") or "").split())
    )
    elapsed = _subagent_elapsed_seconds(row, context.now)
    context_tokens = max(0, _safe_render_int(row.get("context_tokens")))
    context_text = "—" if row.get("context_known") is False else _format_compact_number(context_tokens)
    compact_count = max(0, _safe_render_int(row.get("compact_count")))
    suffix: list[tuple[str, str]] = [
        ("class:tui-muted", f" · {_format_activity_duration(elapsed)}"),
        ("class:tui-muted", f" · ctx {context_text}"),
        ("class:tui-muted", f" · compact {compact_count}"),
    ]
    selected = str(row.get("run_id") or "").strip() == context.selected_agent_run_id
    row_prefix = "› " if selected else "  "
    fixed_without_name: tuple[Fragment, ...] = (
        ("class:tui-agent-selected" if selected else "class:tui-muted", row_prefix),
        (style, f"{icon} "),
        (style, f" · {label}"),
        *suffix,
    )
    description_separator_width = 3 if description else 0
    available_for_name_and_description = max(
        1,
        context.width - display_width_fragments(fixed_without_name) - description_separator_width,
    )
    preferred_name_width = min(28, max(1, display_width_text(raw_name)))
    minimum_description_width = min(12, display_width_text(description)) if description else 0
    name_width = max(
        1,
        min(preferred_name_width, available_for_name_and_description - minimum_description_width),
    )
    name = _truncate_text(raw_name, name_width)
    available_for_description = max(
        0,
        context.width
        - display_width_fragments(fixed_without_name)
        - display_width_text(name)
        - description_separator_width,
    )
    fragments: list[Fragment] = [
        ("class:tui-agent-selected" if selected else "class:tui-muted", row_prefix),
        (style, f"{icon} "),
        ("class:tui-agent-selected" if selected else "class:tui-strong", name),
        (style, f" · {label}"),
    ]
    if description and available_for_description > 0:
        fragments.append(
            ("class:tui-muted", f" · {_truncate_text(description, available_for_description)}")
        )
    fragments.extend(suffix)
    return (_truncate_formatted_line(tuple(fragments), context.width),)


# LLM: successor 只来自 Gateway 摊平的 replaced_by_run_id（来源是 kernel 的 replaced_by 投影），名册行与子代理页头部共用；
#   不从状态或正文推断接替。标注跟在状态标签后，与状态一起预留宽度，不会被职责描述挤掉。
# 函数用途: 被接替的子代理在状态后标出“已被 X 接替”，X 取接替者 run_id 的末段。
def _with_replacement_marker(label: str, successor: object) -> str:
    successor = sanitize_terminal_text(str(successor or "").strip())
    if not successor:
        return label
    return f"{label} · 已被 {successor.rsplit('-', 1)[-1]} 接替"


# LLM: Status-to-style mapping is a pure display projection of the canonical
# enum. Unknown values stay neutral and visibly unknown.
#   failure_label 是 Gateway 用 runner_display_projection 算好的失败类型专属标签，只在终态与等待处理分支替换文字
#   （图标与颜色仍按状态）；TUI 不另写失败类型映射。
# 函数用途: 把子代理结构化状态映射为图标、中文标签和颜色。
def _subagent_status_display(
    status: str,
    *,
    lifecycle_phase: str = "",
    failure_label: str = "",
) -> tuple[str, str, str]:
    phase = str(lifecycle_phase or "").strip().lower()
    if status == "BLOCKED" or status == "PAUSED" and phase == "terminal":
        return "–", f"已结束 · {failure_label or ('受阻' if status == 'BLOCKED' else '暂停')}", "class:tui-subagent-blocked"
    if phase == "terminal" and status in {"PLANNING", "PENDING", "RUNNING"}:
        return "–", "已结束", "class:tui-muted"
    if status == "PLANNING" or phase == "queued":
        return "○", "排队中", "class:tui-subagent-pending"
    if phase == "waiting_descendants":
        return "●", "等待下级", "class:tui-subagent-running"
    if status == "PENDING" or phase == "starting":
        return "○", "启动中", "class:tui-subagent-pending"
    if status == "RUNNING" and phase == "waiting_first_event":
        return "●", "等待模型", "class:tui-subagent-running"
    if status == "RUNNING":
        return "●", "运行中", "class:tui-subagent-running"
    if status == "DONE":
        return "✓", "已完成", "class:tui-subagent-done"
    if status in {"BLOCKED", "PAUSED"}:
        return "!", failure_label or "等待处理", "class:tui-subagent-blocked"
    if status in {"FAILED", "TIMEOUT", "CHANNEL_ERROR"}:
        return "×", failure_label or "失败", "class:tui-error"
    if status in {"CANCELLED", "ABANDONED", "TAKEN_OVER"}:
        return "–", failure_label or "已停止", "class:tui-muted"
    return "?", status or "状态未知", "class:tui-muted"


# LLM: Elapsed time uses child timestamps only; the UI clock never writes back
# or decides whether a heartbeat is stale.
# 函数用途: 计算子代理本次展示的运行时长秒数。
def _subagent_elapsed_seconds(row: dict[str, object], now: float) -> int:
    created_at = _safe_render_float(row.get("created_at"))
    ended_at = _safe_render_float(row.get("ended_at"))
    end = ended_at if ended_at > 0 else max(0.0, float(now or 0.0))
    if created_at <= 0 or end <= 0:
        return 0
    return max(0, int(end - created_at))


# LLM: Duration formatting affects text only and remains stable at minute/hour
# boundaries for golden tests.
# 函数用途: 将秒数格式化为 m:ss 或 h:mm:ss。
def _format_activity_duration(seconds: int) -> str:
    value = max(0, int(seconds or 0))
    hours, remainder = divmod(value, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


# LLM: Invalid display numerics become zero and never affect canonical state.
# 函数用途: 安全读取 renderer 使用的整数。
def _safe_render_int(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


# LLM: Invalid display timestamps become zero and never affect canonical state.
# 函数用途: 安全读取 renderer 使用的时间戳。
def _safe_render_float(value: object) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


# LLM: 中断提示是 终端交互 的专用 transcript 行，由 typed kind 选择；不能靠正文包含 Interrupted 来套样式。
# 函数用途: 显示已确认的用户中断及下一步提示，不添加普通系统消息菱形前缀。
def _render_interrupt_notice(
    block: TuiBlock,
    context: TuiRenderContext,
) -> tuple[FormattedLine, ...]:
    return wrap_fragments(
        (("class:tui-muted", block.text),),
        width=context.width,
    )


# LLM: cache key 不包含无关状态；Todo 的显示活动投影可能不改变原 block seq，必须独立入 key，空闲时排除 spinner。
# 函数用途: 生成可哈希的块渲染版本键，保证执行停止后不会复用旧动画，但保留模型清单事实。
def _block_cache_key(block: TuiBlock, context: TuiRenderContext) -> tuple[Any, ...]:
    key: tuple[Any, ...] = (
        block.block_id,
        block.updated_seq,
        block.phase,
        context.width,
        context.detailed_transcript,
        context.show_all,
    )
    if block.kind == "session_started":
        key += (context.agent_name, context.version, context.model_name, context.workspace)
    if block.role == "connection":
        key += (context.spinner_index % len(SPINNER_GLYPHS),)
    if block.role == "thinking" and block.phase not in {"completed", "failed", "interrupted"}:
        key += _thinking_animation_key(block, context)
    if block.role == "background" and block.phase not in {"completed", "failed", "interrupted"}:
        key += _background_animation_key(block, context)
    if block.role == "compact" and block.phase not in {"completed", "failed", "interrupted"}:
        key += (context.spinner_index % len(SPINNER_GLYPHS),)
    if block.role == "tool_input" and block.phase not in {
        "completed",
        "failed",
        "interrupted",
    }:
        key += _tool_input_animation_key(block, context)
    if block.role == "todo":
        active_execution = bool(block.metadata.get("active_execution"))
        key += (context.todos_expanded, context.todo_viewport_rows, context.todo_scroll_offset, active_execution)
        if active_execution and _todo_has_in_progress_items(block.metadata.get("items")):
            key += (context.spinner_index % len(SPINNER_GLYPHS),)
    return key


# LLM: thinking 动画周期必须同时覆盖 glyph 与该 block 稳定选中的单词高亮长度；禁止用经验魔数造成跨周期错误复用。
# 函数用途: 返回活动 thinking block 的最小完整可见动画缓存键。
def _thinking_animation_key(
    block: TuiBlock,
    context: TuiRenderContext,
) -> tuple[Any, ...]:
    word = _stable_spinner_choice(block.block_id, SPINNER_WORDS)
    animation_cycle = math.lcm(len(SPINNER_GLYPHS), max(1, len(word)))
    return (
        context.spinner_index % animation_cycle,
        int(_spinner_elapsed_seconds(context)),
        context.output_tokens,
        _spinner_is_stalled(context),
    )


# LLM: 工具参数活动行只按动画帧、已接收计数和自身起点秒数失效缓存；
# 不借用全局 spinner 的 token/stall 语义。
# 函数用途: 生成大工具参数临时行的最小动画缓存键。
def _tool_input_animation_key(
    block: TuiBlock,
    context: TuiRenderContext,
) -> tuple[Any, ...]:
    try:
        started_at = max(0.0, float(block.metadata.get("started_at") or 0.0))
        received_chars = max(0, int(block.metadata.get("received_chars") or 0))
    except (TypeError, ValueError):
        started_at = 0.0
        received_chars = 0
    elapsed = (
        int(max(0.0, context.now - started_at))
        if context.now > 0 and started_at > 0
        else 0
    )
    return (
        context.spinner_index % len(SPINNER_GLYPHS),
        received_chars,
        elapsed,
    )


# LLM: Background animation uses its own typed start timestamp and count; it
# must not borrow the completed foreground turn's token/stall metrics.
# 函数用途: 生成后台 Working 的缓存键；刷新失败时保持静态提示，不用动画冒充实时进展。
def _background_animation_key(
    block: TuiBlock,
    context: TuiRenderContext,
) -> tuple[Any, ...]:
    started_at = float(block.metadata.get("started_at") or 0.0)
    elapsed = max(0, int(context.now - started_at)) if started_at and context.now else 0
    return (
        0 if context.background_sync_failed else (
            context.spinner_index % math.lcm(len(SPINNER_GLYPHS), len("Working"))
        ),
        elapsed,
        int(block.metadata.get("active_task_count") or 0),
        context.background_sync_failed,
    )


# LLM: 欢迎卡保持 终端交互 宽/窄结构；实时确认的模型选择优先于启动块旧标签，不从响应正文猜模型。
# 函数用途: 渲染中文欢迎卡和提示，切模型后立即更新模型名，长名继续按列宽裁短。
def _render_welcome(block: TuiBlock, context: TuiRenderContext) -> tuple[FormattedLine, ...]:
    version = str(block.metadata.get("version") or context.version)
    model = str(context.model_name or block.metadata.get("model") or "模型不可用")
    workspace = str(block.metadata.get("workspace") or context.workspace or ".")
    card_width = min(WELCOME_CARD_MAX_WIDTH_CHARS, context.width)
    if card_width >= 80:
        lines = _wide_welcome_card(context.agent_name, version, model, workspace, card_width)
    else:
        lines = _narrow_welcome_card(context.agent_name, version, model, workspace, card_width)
    tip_text = "/help 查看命令 · /status 查看当前会话"
    tip_padding = " " * max(0, context.width - display_width_text("  ↑ " + tip_text))
    lines.extend(
        [
            (),
            (
                ("", "  "),
                ("class:tui-tip-accent", "↑"),
                ("class:tui-muted", " " + tip_text + tip_padding),
            ),
        ]
    )
    return tuple(lines)


# LLM: 宽卡列宽固定由 card_width 推导，所有行都恰好同宽，避免终端 resize 时边框漂移。
# 函数用途: 生成双栏欢迎卡。
def _wide_welcome_card(
    agent_name: str,
    version: str,
    model: str,
    workspace: str,
    card_width: int,
) -> list[FormattedLine]:
    left_width = 49
    right_width = card_width - left_width - 3
    lines = [_welcome_header(agent_name, version, card_width)]
    left_rows: tuple[FormattedLine, ...] = (
        (("class:tui-strong", "欢迎回来！"),),
        *TERMINAL_BUNNY_AVATAR,
        (("class:tui-muted", f"{model} · API" if model else "API"),),
        (("class:tui-muted", workspace),),
    )
    right_rows = (
        ("最近活动", "class:tui-welcome-heading"),
        ("暂无最近活动", "class:tui-muted"),
        (" " + "─" * max(0, right_width - 2) + " ", "class:tui-accent"),
        ("新内容", "class:tui-welcome-heading"),
        ("输入 /help 查看 my-agent 命令", "class:tui-muted"),
    )
    for row_index, left in enumerate(left_rows):
        right, right_style = right_rows[row_index] if row_index < len(right_rows) else ("", "")
        right_text = right if row_index == 2 else (" " + right if right else "")
        lines.append(
            _welcome_row(
                _fit_welcome_fragments(left, left_width),
                _fit_text(right_text, right_width, "left"),
                right_style,
            )
        )
    lines.append((("class:tui-accent", "╰" + "─" * (card_width - 2) + "╯"),))
    return lines


# LLM: 窄卡不硬挤双栏，保留同一标题/Logo/模型/目录信息并让每行严格落在当前宽度内；
#   像素头像裁切后只剩乱块，连紧凑版都放不下时整幅省略。
# 函数用途: 生成单栏欢迎卡。
def _narrow_welcome_card(
    agent_name: str,
    version: str,
    model: str,
    workspace: str,
    card_width: int,
) -> list[FormattedLine]:
    inner_width = max(1, card_width - 2)
    lines = [_welcome_header(agent_name, version, card_width)]
    avatar = next(
        (
            art
            for art in (TERMINAL_BUNNY_AVATAR, TERMINAL_BUNNY_AVATAR_COMPACT)
            if inner_width >= display_width_fragments(art[0])
        ),
        (),
    )
    rows: tuple[FormattedLine, ...] = (
        (("class:tui-strong", "欢迎回来！"),),
        (),
        *avatar,
        (),
        (("class:tui-muted", model),),
        (("class:tui-muted", workspace),),
    )
    for fragments in rows:
        lines.append(
            (
                ("class:tui-accent", "│"),
                *_fit_welcome_fragments(fragments, inner_width),
                ("class:tui-accent", "│"),
            )
        )
    lines.append((("class:tui-accent", "╰" + "─" * inner_width + "╯"),))
    return lines


# LLM: header 只按显示列补边框，版本使用 muted role，过窄时通过 fit 后保持合法边界。
# 函数用途: 渲染欢迎卡顶边标题。
def _welcome_header(agent_name: str, version: str, width: int) -> FormattedLine:
    display_name = "my-agent" if agent_name.replace("-", "").lower() == "myagent" else agent_name
    display_version = version if version.lower().startswith("v") else f"v{version}"
    label = f"{display_name} {display_version}".strip()
    available = max(0, width - 7)
    fitted = _fit_text(label, available, "left").rstrip()
    used = display_width_text("╭─── " + fitted + " ")
    tail = "─" * max(0, width - used - 1) + "╮"
    version_start = fitted.rfind(display_version) if version else -1
    if version_start <= 0:
        return (("class:tui-accent", "╭─── " + fitted + " " + tail),)
    return (
        ("class:tui-accent", "╭─── " + fitted[:version_start]),
        ("class:tui-muted", fitted[version_start:]),
        ("class:tui-accent", " " + tail),
    )


# LLM: 欢迎行接收已经按左栏宽度居中的 styled fragments；边框和右栏 padding 必须维持精确总列宽。
# 函数用途: 生成保留头像多色样式的双栏卡片行。
def _welcome_row(left: FormattedLine, right: str, right_style: str) -> FormattedLine:
    return (
        ("class:tui-accent", "│"),
        *left,
        ("class:tui-welcome-divider", "│"),
        (right_style, right),
        ("class:tui-accent", "│"),
    )


# LLM: 欢迎头像的 styled fragments 只按显示列居中；极窄终端降级为有界纯文本，不能越过卡片边框。
# 函数用途: 把一行彩色终端头像补齐到指定栏宽。
def _fit_welcome_fragments(fragments: FormattedLine, width: int) -> FormattedLine:
    normalized_width = max(0, int(width))
    fragment_width = display_width_fragments(fragments)
    if fragment_width > normalized_width:
        text = _fit_text(fragments_text(fragments), normalized_width, "center")
        return (("class:tui-avatar-hair", text),)
    remaining = normalized_width - fragment_width
    left = remaining // 2
    return (("", " " * left), *fragments, ("", " " * (remaining - left)))


# LLM: 用户正文按 plain fragments 处理，不解析 Markdown；整行背景填到当前宽度并只在首行显示 ❯。
# 函数用途: 渲染一个可换行、多行的用户消息块。
def _render_user(block: TuiBlock, context: TuiRenderContext) -> tuple[FormattedLine, ...]:
    first_prefix = (("class:tui-user-marker", "❯ "),)
    continuation = (("class:tui-user-marker", "  "),)
    wrapped = wrap_fragments(
        (("class:tui-user-text", _bounded_user_text(block.text)),),
        width=context.width,
        first_prefix=first_prefix,
        continuation_prefix=continuation,
    )
    return tuple(_fill_line(line, context.width, "class:tui-user-fill") for line in wrapped)


# LLM: assistant marker 与 Markdown 只做视觉组合；typed process 仍是完整会话消息，
# 不能因为后面还有工具调用就折叠或染成思考色；只有思考块和快捷键提示使用灰色。
# 函数用途: 渲染完整助手 Markdown；包括插话答复和工作进展，均保持正常正文色。
def _render_assistant(block: TuiBlock, context: TuiRenderContext) -> tuple[FormattedLine, ...]:
    content_width = max(1, context.width - 2)
    text = _bounded_render_text(
        block.text,
        max_lines=_ASSISTANT_RENDER_DETAIL_MAX_LINE_COUNT if context.detailed_transcript else _ASSISTANT_RENDER_MAX_LINE_COUNT,
        max_chars=(
            _ASSISTANT_RENDER_DETAIL_MAX_CHARS
            if context.detailed_transcript
            else _ASSISTANT_RENDER_MAX_CHARS
        ),
    )
    markdown_lines = render_markdown(text, MarkdownRenderContext(width=content_width))
    lines: list[FormattedLine] = []
    first_content = True
    for line in markdown_lines:
        # 每行只拼一次可见文本：既有实现把 fragments_text 走两遍（空行判断 + 折叠提示识别），
        # 长历史冷帧里这是每行一次的额外 join；识别规则本身不变。
        line_text = fragments_text(line)
        if not line_text:
            lines.append(())
            continue
        marker = "● " if first_content else "  "
        fold_hint = _is_fold_hint_text(line_text)
        if fold_hint:
            style = "class:tui-muted"
        else:
            style = "class:tui-assistant-marker" if first_content else ""
        if fold_hint:
            # 折叠提示不是模型答复，仍作为辅助文案浅灰显示。
            line = _append_terminal_role(line, "class:tui-muted")
        lines.append(((style, marker), *line))
        first_content = False
    return tuple(lines or [(("class:tui-assistant-marker", "●"),)])


# LLM: thinking 展开/折叠只由 context mode 与 typed phase 决定；实时计数只读已收到文本，
# 不推测模型总长度或完成率。预览预算、完整原文分页和终态自动折叠必须保持一致。
# 函数用途: 渲染活动思考及实时折叠数量，结束后恢复摘要；不为计数排版完整长文本。
def _render_thinking(block: TuiBlock, context: TuiRenderContext) -> tuple[FormattedLine, ...]:
    # 对齐 终端交互：思考统一浅灰（tui-thinking），stalled 不换红；
    # 活动态默认显示内容（实时可见），超长折叠提示展开。
    if block.phase not in {"completed", "failed", "interrupted"}:
        started_at = float(block.metadata.get("started_at") or 0.0)
        elapsed = max(0, int(context.now - started_at)) if started_at and context.now else 0
        word = _stable_spinner_choice(block.block_id, SPINNER_WORDS)
        glyph = SPINNER_GLYPHS[context.spinner_index % len(SPINNER_GLYPHS)]
        title = f"… {elapsed // 60}:{elapsed % 60:02d}"
        suffix = _spinner_status_suffix(block, context)
        activity_lines = wrap_fragments(
            (
                ("class:tui-spinner-highlight", glyph + " "),
                *_animated_spinner_word(word, context.spinner_index),
                ("class:tui-thinking", title),
                ("class:tui-thinking", suffix),
            ),
            width=context.width,
            continuation_prefix=(("class:tui-thinking", "  "),),
        )
        lines: list[FormattedLine] = list(activity_lines)
        if block.text:
            # 先限制Markdown输入，再按视口折叠；不能先排版十万字再丢掉大部分。
            preview, truncated = _thinking_preview_text(block.text, live=True)
            content_lines = _thinking_content_lines(preview, context, closed=False)
            if truncated or len(content_lines) > _THINKING_LIVE_MAX_LINE_COUNT:
                lines.extend(content_lines[:_THINKING_LIVE_MAX_LINE_COUNT])
                lines.extend(
                    _thinking_live_fold_hint(
                        block.text, preview,
                        hidden_preview_lines=max(0, len(content_lines) - _THINKING_LIVE_MAX_LINE_COUNT),
                        context=context,
                    )
                )
            else:
                lines.extend(content_lines)
        return tuple(lines)
    detail = block.text or block.detail
    if not detail:
        return ()
    title = _thinking_title(block)
    # 对齐 终端交互 的 hidePastThinking：流式思考结束后只保留灰色摘要行；
    # Ctrl+O为详细预览，Ctrl+E为完整原文分页；折叠不删除typed block。
    lines: list[FormattedLine] = list(
        wrap_fragments(
            (("class:tui-thinking", f"{title}（Ctrl+O 展开）"),),
            width=context.width,
            first_prefix=(("class:tui-thinking", "∴ "),),
            continuation_prefix=(("class:tui-thinking", "  "),),
        )
    )
    if not context.detailed_transcript:
        return tuple(lines)
    preview, truncated = _thinking_preview_text(detail, live=False)
    content_lines = _thinking_content_lines(preview, context, closed=True)
    lines.extend(content_lines)
    if truncated:
        lines.append((("class:tui-muted", "… 思考预览已折叠，Ctrl+E 分页查看完整原文"),))
    return tuple(lines)


# LLM: 仅裁显示副本，限制Markdown每次排版字数/行数；完整typed block不变，不能用作模型上下文。
# 函数用途: 避免慢模型长思考每个delta或动画帧都重新排版全部历史文本。
def _thinking_preview_text(text: str, *, live: bool) -> tuple[str, bool]:
    char_limit, line_limit = (4_000, 50) if live else (12_000, 200)
    prefix = text[:char_limit]
    rows = prefix.split("\n", line_limit)
    return "\n".join(rows[:line_limit]), len(text) > char_limit or len(rows) > line_limit


# LLM: 计数基于原文换行和有界预览的排版行，两个口径分开显示；跨字符上限的半行
# 计入折叠原文。只用 count 的索引扫描，不复制尾部、不全量 Markdown 排版，不改上下文。
# 函数用途: 随流式增量刷新隐藏行数和接收字符数，单段无换行时也能看见新内容到达。
def _thinking_live_fold_hint(
    text: str, preview: str, *, hidden_preview_lines: int, context: TuiRenderContext,
) -> tuple[FormattedLine, ...]:
    tail_start = len(preview)
    if text[tail_start:tail_start + 1] == "\n":
        tail_start += 1
    hidden_source_lines = (
        text.count("\n", tail_start) + int(not text.endswith("\n"))
        if tail_start < len(text) else 0
    )
    parts = []
    if hidden_source_lines:
        parts.append(f"已折叠 {hidden_source_lines:,} 行原文")
    if hidden_preview_lines:
        label = "另折叠" if parts else "已折叠"
        parts.append(f"{label} {hidden_preview_lines:,} 行预览")
    if not parts:
        parts.append("预览已折叠")
    parts.append(f"已接收 {len(text):,} 字符")
    return wrap_fragments(
        (("class:tui-thinking", " · ".join(parts) + "（Ctrl+O 后 Ctrl+E 查看完整原文）"),),
        width=context.width,
        first_prefix=(("class:tui-thinking", "  … "),),
        continuation_prefix=(("class:tui-thinking", "    "),),
    )


# LLM: 只读 block.metadata 里已经过 compact_progress 白名单的字段；容量数字只在失败事件真带了候选与上限时显示，
#   缺字段不补零、不推断；固定开销只在实测值大于 0 时追加，未知不写“约 0”。改文案要同步 test_tui_block_renderer
#   的压缩失败用例。
# 函数用途: 生成压缩中断/失败那一行红字；“候选过大”失败会附上候选大小、上限、摘要约占多少和实测固定开销，
#   方便判断是摘要太长还是固定开销太大。
def _compact_terminal_label(block: TuiBlock) -> str:
    if block.phase == "interrupted":
        return "上下文压缩已中断"
    label = "上下文压缩失败，原上下文已保留"
    metadata = block.metadata
    error_code = str(metadata.get("error_code") or "").strip()
    if error_code:
        label = f"{label} · {error_code}"
    candidate, ceiling = metadata.get("candidate_tokens"), metadata.get("input_ceiling_tokens")
    if type(candidate) is int and type(ceiling) is int:
        label = f"{label} · 候选 {candidate:,} / 上限 {ceiling:,} tokens"
        if type(metadata.get("summary_tokens")) is int:
            label = f"{label}（摘要约 {metadata['summary_tokens']:,}）"
        fixed = metadata.get("fixed_tokens")
        if type(fixed) is int and fixed > 0:
            label = f"{label} · 固定开销约 {fixed:,}"
    return label


# LLM: Durable Compact renders provider-backed milestones only. Manual control operations cannot
# stream server stages, so they use an explicitly indeterminate moving bar rather than a fake
# percentage; renderer time never becomes compact authority.
# 函数用途: 在 Compact 运行时显示动画；有真实阶段时显示百分比，手动压缩只显示不定进度。
def _render_compact_progress(
    block: TuiBlock,
    context: TuiRenderContext,
) -> tuple[FormattedLine, ...]:
    if block.phase in {"failed", "interrupted"}:
        return wrap_fragments(
            (("class:tui-error", _compact_terminal_label(block)),),
            width=context.width,
            first_prefix=(("class:tui-error", "! "),),
            continuation_prefix=(("class:tui-error", "  "),),
        )
    percent = min(100, max(0, int(block.metadata.get("percent") or 0)))
    stage_key = str(block.metadata.get("stage") or "preparing")
    stage = {
        "preparing": "准备中",
        "summarizing": "正在生成摘要",
        "measuring": "正在重新计量",
        "checkpointing": "正在写恢复点",
        "committing": "正在提交",
        "completed": "已完成",
        "candidate_discarded": "继续当前任务",
        "failed": "失败",
    }.get(stage_key, "处理中")
    bar_width = min(24, max(8, context.width - 48))
    indeterminate = block.metadata.get("indeterminate") is True
    if indeterminate:
        pulse_width = min(5, max(3, bar_width // 4))
        travel = max(1, bar_width - pulse_width)
        cycle = travel * 2
        offset = context.spinner_index % cycle
        start = offset if offset <= travel else cycle - offset
        meter = (
            "─" * start
            + "━" * pulse_width
            + "─" * (bar_width - start - pulse_width)
        )
        progress_text = "处理中"
    else:
        filled = min(bar_width, max(0, int(round(percent * bar_width / 100))))
        meter = "━" * filled + "─" * (bar_width - filled)
        progress_text = f"{percent}% · {stage}"
    source_kind = str(block.metadata.get("source_kind") or "")
    source_label = {
        COMPACT_SOURCE_TRANSCRIPT: "正在压缩会话上下文 ",
        COMPACT_SOURCE_ACTIVE_TURN: "正在整理工具上下文 ",
        COMPACT_SOURCE_TURN_LOCAL: "正在整理当前工具历史 ",
    }.get(source_kind, "正在压缩上下文 ")
    glyph = SPINNER_GLYPHS[context.spinner_index % len(SPINNER_GLYPHS)]
    return wrap_fragments(
        (
            ("class:tui-spinner-highlight", glyph + " "),
            ("class:tui-thinking", source_label),
            ("class:tui-thinking", f"[{meter}] {progress_text}"),
        ),
        width=context.width,
        continuation_prefix=(("class:tui-thinking", "  "),),
    )


# LLM: 该行只能读取已脱敏的工具名/累计字符数与 display timestamp；它不
# 展示参数片段，也不把 ready/字符量解释为工具执行或任务完成。
# 函数用途: 在大 write/apply_patch 参数仍生成时显示一条 终端交互 风格动画进度。
def _render_tool_input_progress(
    block: TuiBlock,
    context: TuiRenderContext,
) -> tuple[FormattedLine, ...]:
    glyph = SPINNER_GLYPHS[context.spinner_index % len(SPINNER_GLYPHS)]
    tool = _tool_display_name(block.title or str(block.metadata.get("tool") or "Tool"))
    try:
        received_chars = max(0, int(block.metadata.get("received_chars") or 0))
        started_at = max(0.0, float(block.metadata.get("started_at") or 0.0))
    except (TypeError, ValueError):
        received_chars = 0
        started_at = 0.0
    details = [f"{_format_compact_number(received_chars)} chars"]
    if context.now > 0 and started_at > 0:
        details.append(_format_duration(max(0.0, context.now - started_at)))
    return wrap_fragments(
        (
            ("class:tui-spinner-highlight", glyph + " "),
            ("class:tui-thinking", f"正在准备 {tool} 参数"),
            ("class:tui-muted", f" · {' · '.join(details)}"),
        ),
        width=context.width,
        continuation_prefix=(("class:tui-thinking", "  "),),
    )


# LLM: 思考正文统一浅灰 + 全角括号包裹；closed 时必须同时为左右两个双列括号预留宽度，
# 否则极窄终端会越过 viewport。活动态只为左括号预留两列。
# 函数用途: 生成不会超过终端显示宽度的括号包裹浅灰思考内容行。
def _thinking_content_lines(
    detail: str,
    context: TuiRenderContext,
    *,
    closed: bool,
) -> list[FormattedLine]:
    wrapper_width = 4 if closed else 2
    rendered = render_markdown(
        detail,
        MarkdownRenderContext(width=max(1, context.width - wrapper_width)),
    )
    last_visible = max((i for i, line in enumerate(rendered) if line), default=-1)
    out: list[FormattedLine] = []
    for idx, line in enumerate(rendered):
        if not line:
            out.append(())
            continue
        # 终端交互 给 Markdown 容器设置 dimColor；这里必须把灰色 role 追加到每个
        # Markdown fragment 的末尾，才能覆盖粗体、代码和链接各自的前景色。
        line = _append_terminal_role(line, "class:tui-thinking-detail")
        if idx == 0:
            out.append((("class:tui-thinking-detail", "（"), *line))
        else:
            out.append((("class:tui-thinking-detail", "  "), *line))
        if closed and idx == last_visible:
            out[-1] = (*out[-1], ("class:tui-thinking-detail", "）"))
    return out


def _thinking_title(block: TuiBlock) -> str:
    try:
        duration = max(0.0, float(block.metadata.get("duration_seconds") or 0.0))
    except (TypeError, ValueError):
        duration = 0.0
    if duration < 1.0:
        return "Thought"
    return f"Thought for {_format_duration(duration)}"


# LLM: 显示上限与 终端交互 的公开 UserPromptMessage 合同一致；只裁 UI 投影，完整 prompt 仍留在 canonical event/执行链。
# 函数用途: 对超长用户消息保留头尾各 2500 字符，并标出中间隐藏行数。
# LLM: 渲染投影截断(头尾保留 + 中间折叠提示); 只作用于渲染层, block.text 原文不变。
# 字符预算先于 Markdown 排版生效（max_chars>0），行预算再作用一次；两者都只影响显示。
# 函数用途: 超长文本渲染前裁剪, 防 TUI 被输出洪水(含无换行巨行)拖垮。
def _bounded_render_text(text: str, *, max_lines: int, max_chars: int = 0) -> str:
    normalized = str(text or "")
    if max_chars > 0 and len(normalized) > max_chars:
        normalized = _clip_render_chars(normalized, max_chars)
    lines = normalized.split("\n")
    if len(lines) <= max_lines:
        return normalized
    head_count = max(1, max_lines * 2 // 3)
    tail_count = max(5, max_lines // 10)
    head = lines[:head_count]
    tail = lines[-tail_count:]
    hidden = len(lines) - head_count - tail_count
    return "\n".join(head) + f"\n… 中间 {hidden} 行已折叠 (ctrl+o 展开更多) …\n" + "\n".join(tail)


# LLM: 字符级折叠与行级折叠同语义：保留头尾、标出隐藏量、给同一个 Ctrl+O 提示；
# 只在渲染投影上工作，不写回 block.text，也不参与任何发给模型的上下文。
# 函数用途: 把超长正文裁到字符预算内，优先保住开头与结尾。
def _clip_render_chars(text: str, max_chars: int) -> str:
    head_chars = max(1, max_chars * 3 // 5)
    tail_chars = max(1, max_chars - head_chars)
    hidden = len(text) - head_chars - tail_chars
    return (
        f"{text[:head_chars]}\n… 中间 {hidden} 字符已折叠 (ctrl+o 展开更多) …\n{text[-tail_chars:]}"
    )


# LLM: role 必须追加在 fragment 原样式之后，让容器级 muted/thinking 前景色覆盖 Markdown token 颜色，同时保留 bold/italic/underline 属性。
# 函数用途: 给一整行所有可见片段追加最终视觉角色，避免只染灰行前缀而正文仍是白色或彩色。
def _append_terminal_role(line: FormattedLine, role: str) -> FormattedLine:
    normalized_role = str(role or "").strip()
    if not normalized_role:
        return line
    return tuple(
        (f"{style} {normalized_role}".strip(), text)
        for style, text in line
    )


# LLM: 折叠提示识别只作用于 renderer 自己生成的固定投影，不得用于状态迁移或模型正文裁决；
# 入口接收已经拼好的可见文本，调用方不得再为同一行调用 fragments_text 第二次。
# 函数用途: 判断一行可见文本是否为 renderer 的中段折叠提示，以便整行使用浅灰提示色。
def _is_fold_hint_text(text: str) -> bool:
    stripped = text.strip()
    return stripped.startswith("… 中间") and "行已折叠" in stripped


def _bounded_user_text(text: str) -> str:
    normalized = str(text or "")
    if len(normalized) <= USER_MESSAGE_MAX_CHARS:
        return normalized
    head = normalized[:USER_MESSAGE_HEAD_CHARS]
    tail = normalized[-USER_MESSAGE_TAIL_CHARS:]
    hidden_lines = normalized[USER_MESSAGE_HEAD_CHARS:-USER_MESSAGE_TAIL_CHARS].count("\n")
    return f"{head}\n… +{hidden_lines} lines …\n{tail}"


# LLM: elapsed 只由 typed turn timestamps 与显式 render clock 计算，墙钟不写回 reducer，也不参与业务超时。
# 函数用途: 返回当前活动回合已经运行的秒数。
def _spinner_elapsed_seconds(context: TuiRenderContext) -> float:
    if context.now <= 0 or context.status_started_at <= 0:
        return 0.0
    return max(0.0, context.now - context.status_started_at)


# LLM: stall 仅表示 typed event 三秒未推进的视觉状态；它不能取消请求、重试模型或改变工具判断。
# 函数用途: 判断当前 spinner 是否应使用停滞错误色。
def _spinner_is_stalled(context: TuiRenderContext) -> bool:
    if context.has_active_tools or context.now <= 0 or context.status_last_event_at <= 0:
        return False
    return context.now - context.status_last_event_at > SPINNER_STALL_AFTER_SECONDS


# LLM: 状态后缀只消费 typed 时间/token 指标与 thinking block 角色；宽度裁剪仍由上层终端 renderer 统一处理。
# 函数用途: 生成 spinner 的 thinking、耗时和输出 token 状态括号。
def _spinner_status_suffix(block: TuiBlock, context: TuiRenderContext) -> str:
    parts: list[str] = []
    elapsed = _spinner_elapsed_seconds(context)
    if elapsed > SPINNER_METRICS_AFTER_SECONDS:
        parts.append(_format_duration(elapsed))
        if context.output_tokens > 0:
            parts.append(f"↓ {_format_compact_number(context.output_tokens)} tokens")
    if block.text or block.detail:
        parts.append("thinking")
    return f" ({' · '.join(parts)})" if parts else ""


# LLM: duration formatter 复刻参考的秒/分/时显示边界，只做视觉格式化，不承担 deadline 或租约计算。
# 函数用途: 将非负秒数格式化为紧凑运行时长。
def _format_duration(seconds: float) -> str:
    total_seconds = max(0, int(seconds))
    if total_seconds < 60:
        return f"{total_seconds}s"
    minutes, remaining_seconds = divmod(total_seconds, 60)
    if minutes < 60:
        return f"{minutes}m {remaining_seconds}s"
    hours, remaining_minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {remaining_minutes}m {remaining_seconds}s"
    days, remaining_hours = divmod(hours, 24)
    return f"{days}d {remaining_hours}h {remaining_minutes}m"


# LLM: token 数字按参考的一位 compact 英文单位显示；输入只来自非负 typed counter。
# 函数用途: 把 token 数量格式化为 900、1.2k、1.0m 等短文本。
def _format_compact_number(value: int) -> str:
    number = max(0, int(value or 0))
    if number < 1_000:
        return str(number)
    if number < 1_000_000:
        return f"{number / 1_000:.1f}k"
    if number < 1_000_000_000:
        return f"{number / 1_000_000:.1f}m"
    return f"{number / 1_000_000_000:.1f}b"


# LLM: Todo is a read-only projection. The header counts typed completed/running
# states and separately reports active child rows not represented by a visible Todo.
# The display-only active_execution projection gates animation, never ledger completion.
# 函数用途: 渲染四行任务窗口；有真实执行才闪动，空闲时把未勾完项显示为待继续，Ctrl-T 不改任务状态。
def _render_todo(block: TuiBlock, context: TuiRenderContext) -> tuple[FormattedLine, ...]:
    items = block.metadata.get("items")
    if not isinstance(items, list) or not items:
        return ()
    public_items = [item for item in items if isinstance(item, dict)]
    active_execution = bool(block.metadata.get("active_execution"))
    visible_items, hidden_count = _todo_window_items(
        public_items,
        expanded=context.todos_expanded,
        viewport_rows=context.todo_viewport_rows,
        scroll_offset=context.todo_scroll_offset,
    )
    completed_count = sum(
        1
        for item in public_items
        if str(item.get("status") or "").strip().lower() == "done"
    )
    in_progress_count = sum(
        1
        for item in public_items
        if str(item.get("status") or "").strip().lower() == "in_progress"
    )
    title = f"📋 任务清单 · 完成 {completed_count}/{len(public_items)}"
    if in_progress_count:
        label = "进行中" if active_execution else "待继续"
        title += f" · {label} {in_progress_count}"
    unrepresented_active_child_count = max(
        0,
        _safe_render_int(block.metadata.get("unrepresented_active_child_count")),
    )
    if unrepresented_active_child_count:
        title += f" · 另有 {unrepresented_active_child_count} 个子代理运行中"
    if hidden_count and context.todos_expanded and context.todo_viewport_rows is not None:
        capacity = max(0, context.todo_viewport_rows - 1)
        start = min(context.todo_scroll_offset, max(0, len(public_items) - capacity))
        title += (
            f" · 显示 {start + 1 if visible_items else 0}-{start + len(visible_items)}/{len(public_items)}"
            "（Shift+↑↓ 滚动 · Ctrl+T 收起）"
        )
    elif hidden_count:
        title += "（Ctrl+T 展开）"
    elif context.todos_expanded and len(public_items) > TODO_COLLAPSED_MAX_ITEM_COUNT:
        title += "（Ctrl+T 收起）"
    lines: list[FormattedLine] = [
        (("class:tui-todo-title", _truncate_text(title, context.width)),)
    ]
    icon_map = {
        "done": "☑ ",
        "pending": "□ ",
        "blocked": "☒ ",
        "skipped": "➖ ",
    }
    style_map = {
        "done": "class:tui-todo-done",
        "in_progress": "class:tui-todo-active",
        "pending": "class:tui-todo-pending",
        "blocked": "class:tui-todo-blocked",
        "skipped": "class:tui-todo-skipped",
    }
    for item in visible_items:
        status = str(item.get("status") or "pending").strip().lower()
        item_title = sanitize_terminal_text(
            " ".join(str(item.get("title") or item.get("id") or "").split())
        )
        if not item_title:
            continue
        style = style_map.get(status, "class:tui-todo-pending")
        icon = (
            SPINNER_GLYPHS[context.spinner_index % len(SPINNER_GLYPHS)] + " "
            if status == "in_progress" and active_execution
            else icon_map.get(status, "□ ")
        )
        prefix = f"  {icon}"
        fitted_title = _truncate_text(
            item_title,
            max(0, context.width - display_width_text(prefix)),
        )
        lines.append(((style, prefix), (style, fitted_title)))
    return tuple(lines)


# LLM: Selection uses typed statuses and original ledger positions only. It preserves one
# recent completion, then running rows, then upcoming work; prose and child names are irrelevant.
# 函数用途: 默认选四条状态窗口；有视口时预留标题行、夹住偏移，不修改任务顺序。
def _todo_window_items(
    items: list[dict[str, object]],
    *,
    expanded: bool,
    viewport_rows: int | None = None,
    scroll_offset: int = 0,
) -> tuple[list[dict[str, object]], int]:
    capacity = len(items) if viewport_rows is None else max(0, int(viewport_rows) - 1)
    if expanded or len(items) <= TODO_COLLAPSED_MAX_ITEM_COUNT:
        start = min(max(0, int(scroll_offset)), max(0, len(items) - capacity)) if expanded and viewport_rows is not None else 0
        visible = list(items[start:start + capacity])
        return visible, len(items) - len(visible)
    statuses = [str(item.get("status") or "pending").strip().lower() for item in items]
    running = [index for index, status in enumerate(statuses) if status == "in_progress"]
    open_items = [
        index for index, status in enumerate(statuses) if status in {"blocked", "pending"}
    ]
    anchor_start = min(running) if running else (open_items[0] if open_items else len(items))
    anchor_end = max(running) if running else anchor_start - 1
    priority: list[int] = []

    # LLM: This local deduplicator preserves priority order without mutating the source rows.
    # 函数用途: 将一个合法下标按优先顺序加入候选，重复项自动跳过。
    def add(index: int) -> None:
        if 0 <= index < len(items) and index not in priority:
            priority.append(index)

    previous_done = next(
        (
            index
            for index in range(anchor_start - 1, -1, -1)
            if statuses[index] in {"done", "skipped"}
        ),
        None,
    )
    if previous_done is not None:
        add(previous_done)
    for index in running:
        add(index)
    for index in range(max(0, anchor_end + 1), len(items)):
        if statuses[index] in {"blocked", "pending"}:
            add(index)
    for index in open_items:
        add(index)
    for index in range(anchor_start - 1, -1, -1):
        if statuses[index] in {"done", "skipped"}:
            add(index)
    for index in range(len(items)):
        add(index)
    selected = sorted(priority[:min(TODO_COLLAPSED_MAX_ITEM_COUNT, capacity)])
    return [items[index] for index in selected], len(items) - len(selected)


# LLM: Animation eligibility comes only from typed in_progress status so render caching and
# periodic refresh never parse task titles or keep idle completed lists ticking.
# 函数用途: 判断一份 Todo 快照里是否存在需要动画的运行项。
def _todo_has_in_progress_items(value: object) -> bool:
    if not isinstance(value, list | tuple):
        return False
    return any(
        isinstance(item, dict)
        and str(item.get("status") or "").strip().lower() == "in_progress"
        for item in value
    )


# LLM: 工具标题/状态/输出只读 structured block/display；diff、write、command 走专用富渲染，未知类型保留通用回退且任何正文都不参与 phase 判断。
# 函数用途: 渲染 终端交互 风格的工具标题、命令输出、写入预览和带行号增删高亮。
def _render_tool(block: TuiBlock, context: TuiRenderContext) -> tuple[FormattedLine, ...]:
    display = block.metadata.get("display")
    public_display = display if isinstance(display, dict) else {}
    title = _tool_title(block, public_display, context.width)
    marker_style = "class:tui-error" if block.phase == "failed" else "class:tui-tool-marker"
    lines: list[FormattedLine] = [
        ((marker_style, "● "), ("class:tui-tool-title", title))
    ]
    display_kind = str(public_display.get("kind") or "")
    if display_kind == "diff":
        return (*lines, *_render_tool_diff(public_display, context))
    if display_kind == "write":
        return (*lines, *_render_tool_write(public_display, context))
    if display_kind == "patch":
        return (*lines, *_render_tool_patch(public_display, context))
    if display_kind == "command":
        return (*lines, *_render_tool_command(block, public_display, context))
    status_text = (str(public_display.get('summary') or '')
                   if display_kind == 'summary' and block.phase not in {'started', 'delta', 'running'}
                   else _tool_status_text(block))
    child_style = "class:tui-error" if block.phase == "failed" else "class:tui-muted"
    detail_lines = status_text.splitlines()
    # R2-1: show_all 也不能全量渲染(工具输出洪水时展开=崩溃); 超上限头尾保留+折叠提示。
    if context.show_all:
        detail_lines = _bounded_render_text(
            "\n".join(detail_lines),
            max_lines=_TOOL_RENDER_DETAIL_MAX_LINE_COUNT,
            max_chars=_TOOL_RENDER_DETAIL_MAX_CHARS,
        ).splitlines()
    visible_lines = detail_lines if context.show_all else detail_lines[:TOOL_PREVIEW_MAX_LINE_COUNT]
    for index, detail_line in enumerate(visible_lines):
        marker = "  ⎿ " if index == 0 else "    "
        wrapped = wrap_fragments(
            ((child_style, detail_line),),
            width=context.width,
            first_prefix=((child_style, marker),),
            continuation_prefix=((child_style, "    "),),
        )
        lines.extend(wrapped)
    hidden_line_count = max(0, len(detail_lines) - len(visible_lines))
    if hidden_line_count:
        lines.extend(
            wrap_fragments(
                (("class:tui-muted", f"… +{hidden_line_count} lines (ctrl+o, then ctrl+e to show all)"),),
                width=context.width,
                first_prefix=(("class:tui-muted", "    "),),
                continuation_prefix=(("class:tui-muted", "    "),),
            )
        )
    return tuple(lines)


# LLM: 工具标题参数只来自公共 metadata 的 invocation 或已脱敏 display.path；实时/恢复共用，不回读原始工具参数。
# 函数用途: 生成 `Bash(command)`、`Update(path)`、`Write(path)` 形式的单行标题。
def _tool_title(block: TuiBlock, display: dict[str, Any], width: int) -> str:
    base = _tool_display_name(block.title or str(block.metadata.get("tool") or "Tool"))
    argument = ""
    display_kind = str(display.get("kind") or "")
    if display_kind in {"diff", "write"}:
        argument = str(display.get("path") or "")
    elif display_kind == "patch":
        raw_files = display.get("files")
        files = [item for item in raw_files if isinstance(item, dict)] if isinstance(raw_files, list) else []
        hidden_files = max(0, int(display.get("hidden_files") or 0))
        if len(files) == 1 and hidden_files == 0:
            argument = str(files[0].get("path") or "")
        elif files or hidden_files:
            argument = f"{len(files) + hidden_files} files"
    elif display_kind == "command" or block.metadata.get("source_kind") == "business_operation":
        argument = str(block.metadata.get("invocation") or "")
    argument = argument.splitlines()[0].strip() if argument else ""
    title = f"{base}({argument})" if argument else base
    return _fit_text(title, max(1, int(width or 1) - 2), "left").rstrip()


# LLM: diff summary 和每一行都来自结构化计数/行表；颜色不能把自然语言 error 误当删除，也不能改变真实工具 phase。
# 函数用途: 绘制增删统计、旧/新行号及红蓝背景的代码差异。
def _render_tool_diff(
    display: dict[str, Any],
    context: TuiRenderContext,
) -> list[FormattedLine]:
    added = max(0, int(display.get("lines_added") or 0))
    removed = max(0, int(display.get("lines_removed") or 0))
    lines: list[FormattedLine] = list(
        wrap_fragments(
            (("class:tui-muted", f"Added {added} lines, removed {removed} lines"),),
            width=context.width,
            first_prefix=(("class:tui-muted", "  ⎿ "),),
            continuation_prefix=(("class:tui-muted", "    "),),
        )
    )
    raw_rows = display.get("lines")
    rows = [row for row in raw_rows if isinstance(row, dict)] if isinstance(raw_rows, list) else []
    visible, hidden = _visible_rich_items(rows, context, normal_limit=TOOL_RICH_PREVIEW_MAX_LINE_COUNT)
    hidden += max(0, int(display.get("hidden_lines") or 0))
    number_width = max(
        2,
        max(
            (
                len(str(row.get("old_line") or ""))
                for row in rows
            ),
            default=0,
        ),
        max(
            (
                len(str(row.get("new_line") or ""))
                for row in rows
            ),
            default=0,
        ),
    )
    for row in visible:
        lines.append(_render_diff_row(row, context.width, number_width))
    if hidden:
        lines.append(_tool_hidden_line(hidden, context))
    return lines


# LLM: 多文件 patch 只组合已经公开脱敏的 diff 子项；展开级别限制文件数量，每个文件内部仍复用统一 diff 行裁剪。
# 函数用途: 显示一次补丁涉及的文件列表，并逐文件绘制红蓝增删差异。
def _render_tool_patch(
    display: dict[str, Any],
    context: TuiRenderContext,
) -> list[FormattedLine]:
    raw_files = display.get("files")
    files = [item for item in raw_files if isinstance(item, dict)] if isinstance(raw_files, list) else []
    if context.show_all:
        visible = files
    else:
        file_limit = 8 if context.detailed_transcript else 2
        visible = files[:file_limit]
    hidden = max(0, len(files) - len(visible)) + max(
        0,
        int(display.get("hidden_files") or 0),
    )
    lines: list[FormattedLine] = list(
        wrap_fragments(
            (
                (
                    "class:tui-muted",
                    f"Updated {len(files) + max(0, int(display.get('hidden_files') or 0))} files",
                ),
            ),
            width=context.width,
            first_prefix=(("class:tui-muted", "  ⎿ "),),
            continuation_prefix=(("class:tui-muted", "    "),),
        )
    )
    for file_display in visible:
        path = str(file_display.get("path") or "")
        lines.extend(
            wrap_fragments(
                (("class:tui-tool-title", path),),
                width=context.width,
                first_prefix=(("class:tui-tool-title", "    "),),
                continuation_prefix=(("class:tui-tool-title", "    "),),
            )
        )
        lines.extend(_render_tool_diff(file_display, context))
    if hidden:
        shortcut = "ctrl+e to show all" if context.detailed_transcript else "ctrl+o to expand"
        lines.extend(
            wrap_fragments(
                (("class:tui-muted", f"… +{hidden} files ({shortcut})"),),
                width=context.width,
                first_prefix=(("class:tui-muted", "    "),),
                continuation_prefix=(("class:tui-muted", "    "),),
            )
        )
    return lines


# LLM: 单行 diff 的 kind/line numbers 是上游白名单事实；超宽源码按显示列裁剪，背景补齐仅是视觉行为。
# 函数用途: 渲染一行 header/context/add/remove，并给增删行填满终端背景色。
def _render_diff_row(row: dict[str, Any], width: int, number_width: int) -> FormattedLine:
    kind = str(row.get("kind") or "context")
    text = str(row.get("text") or "").replace("\t", "    ")
    if kind == "header":
        content = "    " + text
        return (("class:tui-diff-header", _fit_text(content, width, "left")),)
    old_line = "" if row.get("old_line") is None else str(row.get("old_line"))
    new_line = "" if row.get("new_line") is None else str(row.get("new_line"))
    marker = "+" if kind == "add" else "-" if kind == "remove" else " "
    prefix = f" {old_line:>{number_width}} {new_line:>{number_width}} {marker} "
    style = {
        "add": "class:tui-diff-add",
        "remove": "class:tui-diff-remove",
    }.get(kind, "class:tui-diff-context")
    fitted = _fit_text(prefix + text, width, "left")
    return ((style, fitted),)


# LLM: write preview 只消费公开 lines/bytes/binary/mode；二进制绝不尝试语法高亮或文本解码。
# 函数用途: 显示写入行数、字节数和默认十行的可展开内容预览。
def _render_tool_write(
    display: dict[str, Any],
    context: TuiRenderContext,
) -> list[FormattedLine]:
    total_lines = max(0, int(display.get("total_lines") or 0))
    byte_count = max(0, int(display.get("bytes") or 0))
    if display.get("binary") is True:
        return list(
            wrap_fragments(
                (("class:tui-muted", f"Wrote {byte_count} bytes (binary)"),),
                width=context.width,
                first_prefix=(("class:tui-muted", "  ⎿ "),),
                continuation_prefix=(("class:tui-muted", "    "),),
            )
        )
    verb = "Added" if str(display.get("mode") or "") == "append" else "Wrote"
    lines: list[FormattedLine] = list(
        wrap_fragments(
            (("class:tui-muted", f"{verb} {total_lines} lines · {byte_count} bytes"),),
            width=context.width,
            first_prefix=(("class:tui-muted", "  ⎿ "),),
            continuation_prefix=(("class:tui-muted", "    "),),
        )
    )
    raw = display.get("lines")
    content_lines = [str(item) for item in raw] if isinstance(raw, list) else []
    visible, hidden = _visible_rich_items(
        content_lines,
        context,
        normal_limit=WRITE_PREVIEW_MAX_LINE_COUNT,
    )
    hidden += max(0, int(display.get("hidden_lines") or 0))
    number_width = max(2, len(str(total_lines or len(content_lines))))
    for index, content in enumerate(visible, start=1):
        row = f" {index:>{number_width}}  {content.replace(chr(9), '    ')}"
        lines.append((("class:tui-tool-output", _fit_text(row, context.width, "left")),))
    if hidden:
        lines.append(_tool_hidden_line(hidden, context))
    return lines


# LLM: command 结果按结构化 stdout/stderr 分流着色，return_code 只控制错误摘要；任何输出关键词都不能反推成功失败。
# 函数用途: 显示命令退出码、标准输出、红色错误输出和折叠行数。
def _render_tool_command(
    block: TuiBlock,
    display: dict[str, Any],
    context: TuiRenderContext,
) -> list[FormattedLine]:
    return_code = display.get("return_code")
    rows: list[tuple[str, str]] = []
    rows.extend(("stdout", line) for line in str(display.get("stdout") or "").splitlines())
    rows.extend(("stderr", line) for line in str(display.get("stderr") or "").splitlines())
    visible, hidden = _visible_command_items(rows, context)
    lines: list[FormattedLine] = []
    if return_code not in {None, 0}:
        lines.extend(
            wrap_fragments(
                (("class:tui-error", f"Error: Exit code {return_code}"),),
                width=context.width,
                first_prefix=(("class:tui-error", "  ⎿ "),),
                continuation_prefix=(("class:tui-error", "    "),),
            )
        )
    elif not rows:
        lines.append((("class:tui-muted", "  ⎿ Done"),))
    for index, (stream, content) in enumerate(visible):
        marker = "  ⎿ " if index == 0 and not lines else "    "
        style = "class:tui-error" if stream == "stderr" else "class:tui-tool-output"
        if block.phase == "failed" and stream == "stdout":
            style = "class:tui-tool-output-error"
        fitted = _fit_text(marker + content.replace("\t", "    "), context.width, "left")
        lines.append(((style, fitted),))
    if hidden:
        lines.append(_tool_hidden_line(hidden, context))
    return lines


# LLM: rich item 展开级别只由 context 的 Ctrl+O/Ctrl+E 状态决定，内容本身不能触发展开或改变裁剪上限。
# 函数用途: 在普通、详细和全部三种模式下选择通用富展示行。
def _visible_rich_items(
    items: list[Any],
    context: TuiRenderContext,
    *,
    normal_limit: int,
) -> tuple[list[Any], int]:
    if context.show_all:
        return items, 0
    limit = TOOL_RICH_EXPANDED_MAX_LINE_COUNT if context.detailed_transcript else normal_limit
    return items[:limit], max(0, len(items) - limit)


# LLM: command 普通视图优先保留尾部诊断，详细视图保留有界头尾，show_all 才完整展开；选择规则不读取输出含义。
# 函数用途: 选择最有助于查看构建失败尾部的命令输出行，并计算隐藏数量。
def _visible_command_items(
    items: list[tuple[str, str]],
    context: TuiRenderContext,
) -> tuple[list[tuple[str, str]], int]:
    if context.show_all or len(items) <= TOOL_PREVIEW_MAX_LINE_COUNT:
        return items, 0
    if not context.detailed_transcript:
        return items[-TOOL_PREVIEW_MAX_LINE_COUNT:], len(items) - TOOL_PREVIEW_MAX_LINE_COUNT
    limit = TOOL_RICH_EXPANDED_MAX_LINE_COUNT
    if len(items) <= limit:
        return items, 0
    head = limit // 2
    tail = limit - head
    return [*items[:head], *items[-tail:]], len(items) - limit


# LLM: 隐藏行提示只报告显式计数和当前快捷键层级；它不修改 detailed/show_all 状态。
# 函数用途: 生成与 终端交互 一致的 Ctrl+O/Ctrl+E 展开提示行。
def _tool_hidden_line(hidden: int, context: TuiRenderContext) -> FormattedLine:
    shortcut = "ctrl+e to show all" if context.detailed_transcript else "ctrl+o to expand"
    text = f"    … +{max(0, int(hidden))} lines ({shortcut})"
    return (("class:tui-muted", _fit_text(text, context.width, "left")),)


# LLM: 系统与错误消息用 role/severity 样式，不从中文/英文错误关键词猜 severity。
# 函数用途: 渲染普通系统提示、警告或错误块。
def _render_system(block: TuiBlock, context: TuiRenderContext) -> tuple[FormattedLine, ...]:
    style = "class:tui-error" if block.role == "error" else "class:tui-muted"
    marker = "! " if block.role == "error" else "◇ "
    if block.kind == "compact_boundary":
        generation = max(0, int(block.metadata.get("compact_generation") or 0))
        text = block.text or f"Context compacted · generation {generation}"
    elif block.kind == "context_window_compacted":
        before = _format_compact_number(int(block.metadata.get("before_tokens") or 0))
        after = _format_compact_number(int(block.metadata.get("after_tokens") or 0))
        dropped = max(0, int(block.metadata.get("dropped_pairs") or 0))
        generation = max(0, int(block.metadata.get("generation") or 0))
        text = (
            f"Tool history compacted · {before} → {after}"
            f" · removed {dropped} tool pairs · pass {generation}"
        )
    else:
        text = block.text or block.detail or block.title
    return wrap_fragments(
        ((style, text),),
        width=context.width,
        first_prefix=((style, marker),),
        continuation_prefix=((style, "  "),),
    )


# LLM: permission renderer 只显示 reducer overlay options/selection，decision 仍由 input controller typed intent 执行。
# LLM: 审批只投影精确调用与选项；F4 入口允许用户主动切模式，不把可见文案变成自动授权。
# 函数用途: 渲染底部审批面板，并提示如何调整后续主/子代理的审批方式。
def _render_permission(
    permission: TuiPermissionOverlay,
    context: TuiRenderContext,
) -> tuple[FormattedLine, ...]:
    lines: list[FormattedLine] = [
        (("class:tui-permission-accent", "─" * context.width),),
        *wrap_fragments(
            (("class:tui-permission-title", permission.title),),
            width=context.width,
            first_prefix=(("class:tui-permission-title", " "),),
            continuation_prefix=(("class:tui-permission-title", " "),),
        ),
    ]
    if permission.description:
        lines.extend(
            wrap_fragments(
                (("", permission.description),),
                width=max(1, context.width - 4),
                first_prefix=(("", "   "),),
                continuation_prefix=(("", "   "),),
            )
        )
    lines.extend(
        wrap_fragments(
            (("", "是否继续执行？"),),
            width=context.width,
            first_prefix=(("", " "),),
            continuation_prefix=(("", " "),),
        )
    )
    for index, option in enumerate(permission.options):
        label = str(option.get("label") or option.get("id") or f"Option {index + 1}")
        selected = index == permission.selected_index
        prefix = "❯ " if selected else "  "
        style = "class:tui-permission-selected" if selected else ""
        lines.extend(
            wrap_fragments(
                ((style, f"{index + 1}. {label}"),),
                width=context.width,
                first_prefix=((style, prefix),),
                continuation_prefix=((style, "  "),),
            )
        )
    selected_option = permission.options[permission.selected_index]
    feedback_enabled = bool(selected_option.get("feedback_type"))
    hint = " Esc 取消 · F4 权限模式"
    if context.business_thread_active:
        hint += " · Ctrl+G 返回（不表决）"
    if feedback_enabled and not permission.feedback_mode:
        hint += " · Tab 补充说明"
    lines.extend(
        wrap_fragments(
            (("class:tui-muted", hint.strip()),),
            width=context.width,
            first_prefix=(("class:tui-muted", " "),),
            continuation_prefix=(("class:tui-muted", " "),),
        )
    )
    return tuple(lines)


# LLM: 活动判断来自前台 phase 或后台 typed count；不因前台 worker 空闲就把后台插话显示为已结束。
# 函数用途: 为输入回执和快捷键说明提供一致的活动状态，不修改任何任务状态。
def _has_running_conversation(snapshot: TuiViewSnapshot) -> bool:
    return snapshot.status.phase in {"running", "interrupting"} or any(
        block.role == "background" and _safe_render_int(block.metadata.get("active_task_count")) > 0
        for block in snapshot.active_blocks
    )


# LLM: Input status owns only pending/queue receipts, typed context metrics and
# stash state. Todo and agent panels have separate fixed layout regions.
# 函数用途: 在输入框上方固定显示待插入消息、上下文和草稿状态。
def _render_input_status(
    snapshot: TuiViewSnapshot,
    context: TuiRenderContext,
) -> tuple[FormattedLine, ...]:
    lines: list[FormattedLine] = []
    receipt_count = len(snapshot.pending_steers) + len(snapshot.queued_inputs)
    if receipt_count > INPUT_RECEIPT_EXPANDED_ITEM_COUNT:
        lines.extend(
            _render_compact_input_receipts(
                snapshot.pending_steers,
                snapshot.queued_inputs,
                context,
                turn_active=_has_running_conversation(snapshot),
            )
        )
    else:
        if snapshot.pending_steers:
            lines.extend(
                _render_pending_steers(
                    snapshot.pending_steers,
                    context,
                    turn_active=_has_running_conversation(snapshot),
                )
            )
        if snapshot.queued_inputs:
            lines.extend(_render_queue(snapshot.queued_inputs, context))
    if context.context_usage is not None:
        lines.extend(
            _render_context_usage(
                context.context_usage,
                context.width,
                compact_count=context.compact_count,
            )
        )
    elif context.compact_count > 0:
        lines.extend(
            wrap_fragments(
                (
                    (
                        "class:tui-muted",
                        f"Context 将在下次模型调用时刷新 · compact {context.compact_count}",
                    ),
                ),
                width=context.width,
                first_prefix=(("class:tui-context-label", "  ◉ "),),
                continuation_prefix=(("class:tui-context-label", "    "),),
            )
        )
    if context.has_stash:
        lines.extend(
            wrap_fragments(
                (("class:tui-muted", "Stashed (auto-restores after submit)"),),
                width=context.width,
                first_prefix=(("class:tui-muted", "  › "),),
                continuation_prefix=(("class:tui-muted", "    "),),
            )
        )
    lines.extend(render_model_metrics(dict(context.model_metrics), context.width))
    return tuple(lines)


# LLM: Todo is selected from the one reducer-owned task_progress block and may
# overlay exact direct-child statuses for display. Auto-seeded items whose id is
# an exact visible child run id are omitted because the coordinator panel owns
# those rows; active children without an explicit visible Todo link remain a
# separate header count. Snapshot activity gates the local animation projection only;
# the canonical ledger remains unchanged even if the model finishes with incomplete items.
# 函数用途: 生成输入框上方清单、投影真实执行活动及关联子代理状态；空闲保留未完成项但停止闪动，不代替模型打勾。
def _render_fixed_todo(
    snapshot: TuiViewSnapshot,
    context: TuiRenderContext,
) -> tuple[FormattedLine, ...]:
    todo = next(
        (block for block in reversed(snapshot.active_blocks) if block.role == "todo"),
        None,
    )
    if todo is None:
        return ()
    todo = replace(todo, metadata={**todo.metadata, "active_execution": snapshot.has_active_work})
    background = next(
        (
            block
            for block in snapshot.active_blocks
            if block.role == "background"
            and block.phase not in TERMINAL_RENDER_PHASES
        ),
        None,
    )
    if background is None:
        return _render_todo(todo, context)
    child_rows = _subagent_activity_rows(background.metadata.get("subagents"))
    statuses = _todo_child_statuses(child_rows)
    child_run_ids = {
        str(row.get("run_id") or "").strip()
        for row in child_rows
        if str(row.get("run_id") or "").strip()
    }
    items = todo.metadata.get("items")
    if not isinstance(items, list):
        return _render_todo(todo, context)
    visible_items = [
        item
        for item in items
        if not (
            isinstance(item, dict)
            and str(item.get("id") or "").strip() in child_run_ids
        )
    ]
    visible_item_ids = {
        str(item.get("id") or "").strip()
        for item in visible_items
        if isinstance(item, dict) and str(item.get("id") or "").strip()
    }
    unrepresented_active_child_count = _unrepresented_active_child_count(
        child_rows,
        visible_item_ids,
    )
    projected_metadata = {
        **todo.metadata,
        "items": visible_items,
        "unrepresented_active_child_count": unrepresented_active_child_count,
    }
    if not statuses:
        return _render_todo(
            replace(todo, metadata=projected_metadata),
            context,
        )
    projected = [
        _todo_item_with_child_status(item, statuses)
        if isinstance(item, dict)
        else item
        for item in visible_items
    ]
    return _render_todo(
        replace(todo, metadata={**projected_metadata, "items": projected}),
        context,
    )


# LLM: This mapping uses exact child run ids and explicit covers ids with
# canonical child status only; titles, goals, summaries and output never affect it.
# 函数用途: 把派工清单中的子代理项投影为完成、阻塞、跳过或进行中图标。
def _todo_item_with_child_status(
    item: dict[str, object],
    statuses: dict[str, tuple[str, ...]],
) -> dict[str, object]:
    run_id = str(item.get("id") or "")
    linked_statuses = statuses.get(run_id, ())
    if not linked_statuses:
        return dict(item)
    if any(
        status in {"FAILED", "TIMEOUT", "CHANNEL_ERROR", "BLOCKED", "PAUSED"}
        for status in linked_statuses
    ):
        display_status = "blocked"
    elif any(
        status in {"PLANNING", "PENDING", "RUNNING"}
        for status in linked_statuses
    ):
        display_status = "in_progress"
    elif all(status == "DONE" for status in linked_statuses):
        display_status = "done"
    elif all(
        status in {"DONE", "CANCELLED", "ABANDONED", "TAKEN_OVER"}
        for status in linked_statuses
    ):
        display_status = "skipped"
    else:
        return dict(item)
    return {**item, "status": display_status}


# LLM: One child may explicitly cover multiple Todo ids and multiple children
# may share one id. The join remains exact and status aggregation stays view-only.
# 函数用途: 建立 Todo 项 ID 到直属子代理状态的结构化关联表。
def _todo_child_statuses(
    rows: list[dict[str, object]],
) -> dict[str, tuple[str, ...]]:
    collected: dict[str, list[str]] = {}
    for row in rows:
        status = str(row.get("status") or "").upper()
        run_id = str(row.get("run_id") or "").strip()
        raw_progress_ids = row.get("progress_item_ids")
        progress_ids = (
            [str(value).strip() for value in raw_progress_ids if str(value or "").strip()]
            if isinstance(raw_progress_ids, list | tuple)
            else []
        )
        for item_id in dict.fromkeys(([run_id] if run_id else []) + progress_ids):
            collected.setdefault(item_id, []).append(status)
    return {key: tuple(values) for key, values in collected.items()}


# LLM: This count uses only canonical active child statuses and explicit
# progress_item_ids. It describes display coverage and must never infer a Todo link
# from child names, goals, descriptions or run output.
# 函数用途: 统计仍在运行但没有映射到当前可见 Todo 项的直属子代理，避免清单全勾时误显得已经停工。
def _unrepresented_active_child_count(
    rows: list[dict[str, object]],
    visible_item_ids: set[str],
) -> int:
    count = 0
    for row in rows:
        if str(row.get("status") or "").strip().upper() not in {
            "PLANNING",
            "PENDING",
            "RUNNING",
        }:
            continue
        raw_progress_ids = row.get("progress_item_ids")
        progress_ids = (
            {
                str(value).strip()
                for value in raw_progress_ids
                if str(value or "").strip()
            }
            if isinstance(raw_progress_ids, list | tuple)
            else set()
        )
        if progress_ids & visible_item_ids:
            continue
        count += 1
    return count


# LLM: The coordinator panel consumes exact Goal and child rows from the
# removable background activity block and stays outside transcript/history like
# 终端交互. An active or paused Goal keeps the panel visible without a task.
# 函数用途: 生成输入框下方的 Goal/直属子代理固定面板；两者都没有时不占高度。
def _render_fixed_agent_panel(
    snapshot: TuiViewSnapshot,
    context: TuiRenderContext,
) -> tuple[FormattedLine, ...]:
    background = next(
        (
            block
            for block in snapshot.active_blocks
            if block.role == "background"
            and block.phase not in TERMINAL_RENDER_PHASES
        ),
        None,
    )
    return _render_subagent_panel(background, context) if background is not None else ()


# LLM: The persistent strip shows total usage, the canonical committed compact count, and the
# exact trigger derived from the same provider-visible token budget.
# Protocol-specific prompt/messages/tools breakdown stays in /context because text mode folds
# messages and tools into prompt and would otherwise render misleading zeroes.
# 函数用途: 常驻行显示上下文总量、占比、已压缩次数和自动压缩点；详细构成留给 /context。
def _render_context_usage(
    usage: TuiContextUsage,
    width: int,
    *,
    compact_count: int = 0,
) -> tuple[FormattedLine, ...]:
    available = max(1, int(width or 1))
    current = max(0, int(usage.current_tokens or 0))
    window = max(0, int(usage.context_window_tokens or 0))
    trigger = max(0, int(usage.compact_trigger_tokens or 0))
    percent = min(999, round(current * 100 / window)) if window > 0 else 0
    trigger_percent = (
        min(100, max(0, round(trigger * 100 / window)))
        if trigger > 0 and window > 0
        else 0
    )
    style = _context_usage_style(current, trigger, window)
    estimate = "~" if usage.estimated else ""
    compact = max(0, int(compact_count or 0))

    if available >= 72:
        text = (
            f"Context {estimate}{_format_compact_number(current)}/{_format_compact_number(window)}"
            f" · {percent}% · compact {compact} · 压缩点 {trigger_percent}%"
            f"{_context_model_suffix(usage.model_name, usage.reasoning_level)}"
        )
    elif available >= 40:
        text = (
            f"Ctx {estimate}{_format_compact_number(current)}/{_format_compact_number(window)}"
            f" · {percent}% · c{compact} · 点{trigger_percent}%"
        )
    else:
        text = f"Ctx {percent}% · c{compact} · 点{trigger_percent}%"
    return wrap_fragments(
        ((style, text),),
        width=available,
        first_prefix=(("class:tui-context-label", "  ◉ "),),
        continuation_prefix=(("class:tui-context-label", "    "),),
    )


# LLM: 只拼快照自带的短标签（model_visible_context_usage.v1 的 model_name / reasoning_level），没有就不拼，旧 Gateway
#   的事件保持原行不变；"off" 显示"关"，其它档位照原值显示（auto 表示交给模型默认）。
# 函数用途: 在压缩点后面接上"· 模型名 · 思考 档位"。
def _context_model_suffix(model_name: str, reasoning_level: str) -> str:
    text = f" · {model_name}" if model_name else ""
    if reasoning_level:
        text += f" · 思考 {'关' if reasoning_level == 'off' else reasoning_level}"
    return text


# LLM: /context沿状态栏同一对象展示分量及明确来源；缺raw/calibrated保持未知，不重算历史或压缩策略。
# 函数用途: 把底部状态栏正在使用的上下文快照展开成普通用户看得懂的详细中文报告。
def render_tui_context_usage_report(
    usage: TuiContextUsage | None,
    *,
    compact_count: int = 0,
) -> str:
    compact = max(0, int(compact_count or 0))
    if usage is None:
        return (
            "上下文：尚无最近一次模型调用前的真实快照。\n"
            "发送一条普通消息后，/context 会与底部 Context 使用同一份数据刷新。\n"
            f"已完成 compact：{compact} 次"
        )
    current = max(0, int(usage.current_tokens or 0))
    window = max(0, int(usage.context_window_tokens or 0))
    trigger = max(0, int(usage.compact_trigger_tokens or 0))
    percent = current * 100.0 / window if window > 0 else 0.0
    filled = min(20, max(0, int(round(min(100.0, percent) / 5.0))))
    meter = "█" * filled + "░" * (20 - filled)
    accuracy = "估算" if usage.estimated else "供应商计量"
    lines = [
        "上下文用量（与底部状态栏同一份最近快照）",
        (
            f"总量（{accuracy}）：{meter} {current:,} / {window:,} tokens"
            f"（{percent:.1f}%）"
            if window > 0
            else f"总量（{accuracy}）：{current:,} tokens；模型窗口未知"
        ),
    ]
    if usage.raw_estimated_tokens is None or usage.calibrated_tokens is None:
        lines.append("原始估算/校准来源：未知（旧快照或未提供）")
    else:
        lines.append(f"原始估算：{usage.raw_estimated_tokens:,}；当前预算估算：{usage.calibrated_tokens:,} tokens")
        lines.append(f"计量来源：{usage.measurement_kind}（{usage.counter_id}）")
    if usage.protocol == "native":
        lines.extend(
            (
                f"固定与本轮提示：{max(0, int(usage.prompt_tokens or 0)):,} tokens",
                f"对话与工具消息：{max(0, int(usage.messages_tokens or 0)):,} tokens",
                f"待注入运行说明：{max(0, int(usage.runtime_guidance_tokens or 0)):,} tokens",
                f"工具定义：{max(0, int(usage.tool_schema_tokens or 0)):,} tokens",
            )
        )
    else:
        lines.append(
            f"合并后的提示输入：{max(0, int(usage.prompt_tokens or current)):,} tokens"
        )
        lines.append("当前接口未把消息、运行说明和工具定义可靠拆开。")
    if trigger > 0:
        trigger_percent = trigger * 100.0 / window if window > 0 else 0.0
        remaining = max(0, trigger - current)
        state = "已到压缩点" if remaining == 0 else f"还差约 {remaining:,} tokens"
        lines.append(
            f"自动 compact 压缩点：{trigger:,} tokens"
            + (f"（{trigger_percent:.1f}%）" if window > 0 else "")
            + f"；{state}"
        )
    else:
        lines.append("自动 compact 压缩点：当前模型窗口不足，暂无法计算")
    lines.append(f"已完成 compact：{compact} 次")
    return "\n".join(lines)


# LLM: Color bands are projections of the runtime-owned compact line: safe below 80% of the
# trigger, warning near it, and danger at/above it. They never trigger compaction themselves.
# 函数用途: 根据实际 compact 线选择上下文状态颜色，只影响显示。
def _context_usage_style(current: int, trigger: int, window: int) -> str:
    effective_trigger = trigger if trigger > 0 else window
    if effective_trigger <= 0:
        return "class:tui-context-safe"
    if current >= effective_trigger:
        return "class:tui-context-danger"
    if current * 5 >= effective_trigger * 4:
        return "class:tui-context-warning"
    return "class:tui-context-safe"


# LLM: Pending steer receipts stay fixed above the composer while scrolled history continues to
# move. A terminal child changes only the truthful label: absence of a consumed event cannot be
# presented as future delivery or promoted to user history.
# 函数用途: 显示尚未获模型消费确认的补充消息；子代理结束后明确标为不再自动重发。
def _render_pending_steers(
    pending_steers: tuple[TuiPendingSteer, ...],
    context: TuiRenderContext,
    *,
    turn_active: bool = True,
) -> tuple[FormattedLine, ...]:
    if context.width < 4:
        return ()
    child_terminal = bool(
        context.focused_agent_run_id
        and context.focused_agent_status in FOCUSED_AGENT_TERMINAL_STATUSES
    )
    queued = tuple(item for item in pending_steers if item.state != "submitted")
    submitted = tuple(item for item in pending_steers if item.state == "submitted")
    lines: list[FormattedLine] = []
    if queued:
        if child_terminal:
            label = "子代理已结束；以下插话未获模型消费确认，不会自动重发"
        elif turn_active:
            label = "工具正在运行，插话已排队" if context.has_active_tools else "插话已排队，等待当前回合接收"
        else:
            # 主回合已经终态:再承诺"下一次工具调用"就是假话(那一轮不会再有工具调用)。
            label = "当前回合已结束；以下插话未获模型消费确认"
        lines.extend(_pending_steer_label(label, context))
        for item in queued:
            lines.extend(_render_pending_input_message(item.text, context, italic=False))
    if submitted:
        # 正文已经按原提交位置进入上方历史,这里只说明"已提交/未确认"的真实状态,不重复正文,
        # 也绝不再说"将在下一次工具调用后送入"(那会让用户以为还没送进去)。
        if child_terminal:
            label = "子代理已结束；以下插话已送入但未获模型确认，不会自动重发"
        elif turn_active:
            label = "已送入当前回合，等待模型回应"
        else:
            label = "已送入当前回合但未获模型确认；不会自动重发"
        lines.extend(_pending_steer_label(label, context))
    return tuple(lines)


# LLM: 等待区标题只是文案投影,不参与任何状态判定;身份与状态完全来自 typed 事件。
# 函数用途: 按统一缩进渲染一条等待区说明行。
def _pending_steer_label(label: str, context: TuiRenderContext) -> tuple[FormattedLine, ...]:
    return wrap_fragments(
        (("class:tui-muted", label),),
        width=context.width,
        first_prefix=(("class:tui-muted", "• "),),
        continuation_prefix=(("class:tui-muted", "  "),),
    )


# LLM: A receipt flood stays fully authoritative in TuiViewSnapshot, while this projection keeps
# only one bounded preview per group. It mirrors 终端交互's queue-placeholder geometry and must
# never delete, reorder, consume, or acknowledge an underlying input.
# 函数用途: 当补充消息和后续队列很多时压成最多五行摘要，保证小终端仍能显示正文与输入框。
def _render_compact_input_receipts(
    pending_steers: tuple[TuiPendingSteer, ...],
    queued_inputs: tuple[TuiQueuedInput, ...],
    context: TuiRenderContext,
    *,
    turn_active: bool = True,
) -> tuple[FormattedLine, ...]:
    if context.width < 4:
        return ()
    child_terminal = bool(
        context.focused_agent_run_id
        and context.focused_agent_status in FOCUSED_AGENT_TERMINAL_STATUSES
    )
    lines: list[FormattedLine] = []

    def append_single_line(text: str, *, italic: bool = False) -> None:
        style = "class:tui-muted italic" if italic else "class:tui-muted"
        leading_spaces = len(str(text or "")) - len(str(text or "").lstrip(" "))
        fitted = _fit_text(
            " " * leading_spaces + " ".join(str(text or "").split()),
            context.width,
            "left",
        ).rstrip()
        lines.append(((style, fitted),) if fitted else ())

    queued_steers = tuple(item for item in pending_steers if item.state != "submitted")
    submitted_steers = tuple(item for item in pending_steers if item.state == "submitted")
    if queued_steers:
        # 与完整等待视图同源的真实终态:主回合/子代理已结束时不得再承诺"等待接收"或"下一次工具调用"。
        if child_terminal:
            pending_label = "• 子代理已结束；插话未获消费确认"
        elif turn_active:
            pending_label = "• 工具正在运行，插话已排队" if context.has_active_tools else "• 等待当前回合接收"
        else:
            pending_label = "• 当前回合已结束；插话未获消费确认"
        append_single_line(f"{pending_label}（{len(queued_steers)} 条）")
        append_single_line(f"  ↳ {queued_steers[0].text}")
    if submitted_steers:
        # 已提交项的正文已经在历史里,压缩视图只报数量与真实状态,不重复正文。
        if child_terminal:
            submitted_label = "• 子代理已结束；插话已送入但未获确认"
        elif turn_active:
            submitted_label = "• 已送入当前回合（等待模型回应）"
        else:
            submitted_label = "• 已送入当前回合但未获模型确认"
        append_single_line(f"{submitted_label}（{len(submitted_steers)} 条）")
    if queued_inputs:
        append_single_line(f"• 已排队的后续消息（{len(queued_inputs)} 条）")
        append_single_line(f"  ↳ {queued_inputs[0].text}", italic=True)
        append_single_line(
            "    ↑ 取回并编辑排队消息" if any(item.editable for item in queued_inputs)
            else "    已交宿主排队，当前仅观察，不能取回编辑"
        )
    return tuple(lines)


# LLM: queue renderer uses reducer order and stays in the fixed composer-adjacent pane. Chinese
# display copy must not disappear when the user scrolls away from the transcript bottom.
# 函数用途: 把运行中排队的下一回合输入用中文固定显示在输入框上方。
def _render_queue(
    queued_inputs: tuple[TuiQueuedInput, ...],
    context: TuiRenderContext,
) -> tuple[FormattedLine, ...]:
    if context.width < 4:
        return ()
    lines: list[FormattedLine] = []
    lines.extend(
        wrap_fragments(
            (("class:tui-muted", "已排队的后续消息"),),
            width=context.width,
            first_prefix=(("class:tui-muted", "• "),),
            continuation_prefix=(("class:tui-muted", "  "),),
        )
    )
    for item in queued_inputs:
        text = item.text if item.editable else f"[宿主已接管，仅观察] {item.text}"
        lines.extend(_render_pending_input_message(text, context, italic=True))
    lines.extend(
        wrap_fragments(
            (("class:tui-muted",
              "↑ 取回并编辑排队消息" if any(item.editable for item in queued_inputs)
              else "已交宿主排队，当前仅观察，不能取回编辑"),),
            width=context.width,
            first_prefix=(("class:tui-muted", "    "),),
            continuation_prefix=(("class:tui-muted", "    "),),
        )
    )
    return tuple(lines)


# LLM: Each pending-input message uses a three-line preview limit so one huge paste
# cannot consume the entire composer-adjacent pane. Truncation affects display only.
# 函数用途: 用箭头缩进渲染一条待处理消息，超过三行时显示省略号。
def _render_pending_input_message(
    text: str,
    context: TuiRenderContext,
    *,
    italic: bool,
) -> tuple[FormattedLine, ...]:
    style = "class:tui-muted italic" if italic else "class:tui-muted"
    wrapped = wrap_fragments(
        ((style, str(text or "")),),
        width=context.width,
        first_prefix=(("class:tui-muted", "  ↳ "),),
        continuation_prefix=(("class:tui-muted", "    "),),
    )
    visible = list(wrapped[:PENDING_INPUT_PREVIEW_LINE_COUNT])
    if len(wrapped) > PENDING_INPUT_PREVIEW_LINE_COUNT:
        visible.append((("class:tui-muted", "    …"),))
    return tuple(visible)


# LLM: 只装饰普通主会话底栏；状态/帮助独占原宽度，快捷键与尾标共享列预算，展示不改变路由或导航状态。
# 函数用途: 保留各页控制提示，只在快捷键后追加正总量后台 Agent 和驻留进程徽标。
def _render_footer(snapshot: TuiViewSnapshot, context: TuiRenderContext) -> FormattedLine:
    # 子代理run不是主会话路由作用域，保留原精确控制提示，不拿主线程模式覆盖子页。
    if context.focused_agent_run_id or (context.selected_agent_run_id and
            not context.selected_agent_run_id.startswith(('business:', 'bg:', 'goal:'))):
        return _render_footer_base(snapshot, context)
    if context.business_list_active or context.business_thread_active:
        text = '  Ctrl+G 返回 · '
        text += 'Enter 下钻/下一页 · ↑↓ 选择' if context.business_list_active else '/help 命令 · 输入发往本后台会话 · /tree 子树 · /log 日志 · /history 下一页'
        if context.business_thread_active:
            identity = {'available': '可接单', 'suspended': '已挂起', 'retiring': '退役中', 'retired': '已退役'}.get(context.business_identity_state, '未知')
            work = {'idle': '待命', 'running': '运行中', 'waiting': '等待', 'queued': '排队', 'failed': '失败',
                    'completed': '已完成', 'cancelled': '已取消'}.get(context.business_work_state, '未知')
            text += f' · 身份：{identity} · 工作：{work}'
        if context.notice:
            text += ' · ' + context.notice
        style = 'class:tui-context-warning' if context.notice_kind == 'warning' else 'class:tui-muted'
        return ((style, _fit_text(text, context.width, 'left').rstrip()),)
    if not context.background_watch_active and snapshot.permission is None:
        if (context.is_pasting or context.background_sync_failed or context.help_open
                or any(block.role == 'connection' for block in snapshot.active_blocks)):
            return _render_footer_base(snapshot, context)
        business_selected = context.selected_agent_run_id == 'business:agents'
        business_badge = ''
        if isinstance(context.background_agent_count, int) and context.background_agent_count > 0:
            count = str(context.background_agent_count)
            running = '未知' if context.background_agent_running_count is None else int(context.background_agent_running_count)
            business_badge = f' · {"› " if business_selected else ""}后台Agent：运行 {running} / 总 {count}'
            business_badge = _fit_text(business_badge, context.width, 'left').rstrip()
        process_selected = context.selected_agent_run_id == 'bg:watch'
        process_badge = ''
        if context.background_process_count:
            process_badge = f' · {"› " if process_selected else ""}⚡ 后台驻留 {context.background_process_count} 项'
            process_badge = _fit_text(process_badge, context.width - display_width_text(business_badge), 'left').rstrip()
        if context.notice:
            b_width = display_width_text(business_badge)
            p_width = display_width_text(process_badge)
            if context.width - b_width - p_width >= 24:
                pass
            elif context.width - b_width >= 24:
                process_badge = ''
            else:
                business_badge = ''
                process_badge = ''
        remaining = context.width - display_width_text(business_badge) - display_width_text(process_badge)
        # 尾标占满时不再构造最小一列的上下文，避免额外拼出一个省略号。
        base = _render_footer_base(snapshot, replace(
            context, width=remaining,
            selected_agent_run_id='' if process_selected else context.selected_agent_run_id,
        )) if remaining > 0 else ()
        business_style = 'class:tui-agent-selected' if business_selected else 'class:tui-bg-watch'
        badge_style = 'class:tui-agent-selected' if process_selected else 'class:tui-bg-watch'
        business_fragments = ((business_style, business_badge),) if business_badge else ()
        badge_fragments = ((badge_style, process_badge),) if process_badge else ()
        # 保留已公布的驻留入口紧随原控制栏；新增团队徽标不插入两者之间。
        return (*base, *badge_fragments, *business_fragments)
    if context.background_watch_active:
        text = "  Ctrl+G / Esc 返回 · 后台进程只读观察 · ↑↓ 切换输出"
        if context.notice:
            text += " · " + context.notice
        style = "class:tui-context-warning" if context.notice_kind == "warning" else "class:tui-muted"
        return ((style, _fit_text(text, context.width, "left").rstrip()),)
    return _render_footer_base(snapshot, context)


def _background_sync_warning(observation: TuiSyncObservation | None) -> str:
    if observation is None:
        return "  状态刷新失败，显示上次状态；正在重试"
    target = {
        "selected_agent": "子代理详情",
        "active_task": "后台任务",
        "active_tasks": "后台任务",
        "goal": "目标",
        "subagent": "子代理列表",
        "subagents": "子代理列表",
        "task_progress": "任务进度",
        "context_usage": "上下文用量",
    }.get(observation.view, "状态")
    if observation.reason == "PROJECTION_PERMISSION_REPAIR_REQUIRED":
        # 重读无效：目录权限须由属主写端收紧，提示修复动作而不是“正在重试”。
        return f"  {target}读取被拒：默认存储目录可重启 Gateway 修复；自定义路径请使用 0700 专用目录后刷新。"
    if observation.source == "http":
        reason = f"HTTP {observation.http_status}"
    elif observation.source == "transport":
        reason = "响应超时" if "timeout" in observation.reason.lower() else "连接失败"
    elif observation.source == "decode":
        reason = "响应格式错误"
    elif observation.source == "view":
        reason = "视图读取失败"
    else:
        reason = "来源未确认"
    return f"  {target}刷新失败（{reason}），正在重试"


# LLM: 完成计时只在消息流；主代理 Esc、/stop 与 Goal 暂停仍各守原控制范围，不解析文案授控制权。
# 函数用途: 保留结束后的常驻快捷键，以及原权限/通知/子代理底栏。
def _render_footer_base(snapshot: TuiViewSnapshot, context: TuiRenderContext) -> FormattedLine:
    if snapshot.permission is not None:
        return ()
    if any(block.role == "connection" for block in snapshot.active_blocks):
        text = "  Connecting…"
        return (("class:tui-muted", _fit_text(text, context.width, "left").rstrip()),)
    if context.is_pasting:
        text = "  Pasting text…"
        return (("class:tui-muted", _fit_text(text, context.width, "left").rstrip()),)
    if context.background_sync_failed:
        text = _background_sync_warning(context.background_sync_observation)
        return (("class:tui-context-warning", _fit_text(text, context.width, "left").rstrip()),)
    if context.help_open:
        return _render_help_footer(context.width)
    if context.detailed_transcript:
        text = (
            "  Showing detailed transcript · ctrl+o to toggle"
            + (" · ctrl+e to show all" if not context.show_all else "")
        )
        if display_width_text(text) > context.width:
            text = "  Detailed · ctrl+o" + (" · ctrl+e all" if not context.show_all else "")
        return (("class:tui-muted", _fit_text(text, context.width, "left").rstrip()),)
    # 网络回执、复制和停止反馈必须短暂覆盖常驻快捷键，否则用户只会看见
    # “Ctrl+G/Esc”而误以为刚才的输入或操作没有发生。
    if context.notice:
        style = "class:tui-context-warning" if context.notice_kind == "warning" else "class:tui-muted"
        return ((
            style,
            _fit_text("  " + context.notice, context.width, "left").rstrip(),
        ),)
    history_hint = _history_mouse_hint(context)
    if context.focused_agent_run_id:
        if context.focused_agent_status in {
            "DONE",
            "FAILED",
            "BLOCKED",
            "CHANNEL_ERROR",
            "TIMEOUT",
            "CANCELLED",
            "ABANDONED",
            "TAKEN_OVER",
        }:
            text = f"  Ctrl+G 返回 · 已结束，只读 · {history_hint}"
        else:
            text = f"  Ctrl+G 返回 · Esc 停止 · {history_hint}"
        return (("class:tui-muted", _fit_text(text, context.width, "left").rstrip()),)
    if context.selected_agent_run_id:
        if context.selected_agent_run_id.startswith("goal:"):
            action = "Enter 查看/编辑 Goal"
            text = f"  ↑↓ 选择 · {action} · {history_hint}"
            if context.expanded_goal_id:
                text = f"  Ctrl+G 收起 Goal · ↑↓ 选择 · {history_hint}"
        else:
            text = f"  ↑↓ 选择 · Enter 查看 · {history_hint}"
        if _has_running_conversation(snapshot):
            text += " · Esc 中断本轮"
        return (("class:tui-muted", _fit_text(text, context.width, "left").rstrip()),)
    if _has_running_conversation(snapshot):
        text = f"  Esc 中断本轮 · /stop 停止任务 · {history_hint}"
        return (("class:tui-muted", _fit_text(text, context.width, "left").rstrip()),)
    text = f"  ? 快捷键 · F4 权限 · {history_hint}"
    return (("class:tui-muted", _fit_text(text, context.width, "left").rstrip()),)


# LLM: footer 必须从 typed mouse mode 说明当前真实交互；不得固定显示 F6 滚轮而在默认已开启时误导用户。
# 函数用途: 生成鼠标及 F6 提示；窄屏为后台徽标留空间但保留 F6 入口。
def _history_mouse_hint(context: TuiRenderContext) -> str:
    if context.mouse_capture_enabled:
        if context.width < 90:
            return "PgUp 历史 · F6 原生模式"
        return "滚轮/PgUp/Ctrl+Home 历史 · 拖选/右键复制 · F6 原生模式"
    return "PgUp/Ctrl+Home 历史 · F6 恢复滚轮"


# LLM: 帮助只列真实接通的输入/导航能力；宽屏三列、窄屏单列由 width 决定，不能为参考产品独有功能造空入口。
# 函数用途: 生成 `?` 切换的快捷键帮助文本，换行仍保留 fragment 样式供动态 footer 计算高度。
def _render_help_footer(width: int) -> FormattedLine:
    available = max(1, int(width or 1) - 4)
    rows: list[str] = []
    if available >= 72:
        column_width = max(20, available // len(HELP_SHORTCUT_GROUPS))
        row_count = max(len(group) for group in HELP_SHORTCUT_GROUPS)
        for row_index in range(row_count):
            columns = [
                _fit_text(
                    group[row_index] if row_index < len(group) else "",
                    column_width,
                    "left",
                )
                for group in HELP_SHORTCUT_GROUPS
            ]
            rows.append("  " + "".join(columns).rstrip())
    else:
        for group_index, group in enumerate(HELP_SHORTCUT_GROUPS):
            if group_index:
                rows.append("")
            rows.extend("  " + _fit_text(item, available, "left").rstrip() for item in group)
    return (("class:tui-muted", "\n".join(rows)),)


# LLM: tool phase 到用户文案的映射只使用 typed phase/detail；detail 已由 adapter 做脱敏和有界处理。
# 函数用途: 返回工具子行内容。
def _tool_status_text(block: TuiBlock) -> str:
    if block.phase == "waiting_permission":
        return "等待授权…"
    if block.phase in {"started", "delta", "running"}:
        return block.detail or "Running…"
    if block.phase == "failed":
        return block.detail or "Failed"
    if block.phase == "interrupted":
        return block.detail or "已中断"
    return block.detail or "Done"


# LLM: display-name 映射只替换 my-agent 已知工具名称；开放世界未知 name 原样显示。
# 函数用途: 将 registry 工具名映射为参考界面惯用短名。
def _tool_display_name(name: str) -> str:
    normalized = str(name or "Tool")
    return {
        "run_command": "Bash",
        "read_file": "Read",
        "write_file": "Write",
        "edit_file": "Update",
        "apply_patch": "Update",
        "web_fetch": "WebFetch",
        "web_search": "WebSearch",
        "workflows": "工作流",
        "read_artifact": "读取归档",
    }.get(normalized, normalized)


# LLM: block 间只保留一个空行，块内部的 Markdown 空行不被压缩。
# 函数用途: 将非空 block 追加到 transcript。
def _append_block(lines: list[FormattedLine], block_lines: tuple[FormattedLine, ...]) -> None:
    if not block_lines:
        return
    if lines and fragments_text(lines[-1]):
        lines.append(())
    lines.extend(block_lines)


# LLM: spinner 文案选择使用稳定 digest 而非 Python hash/random，保证同 block resize/replay 不跳词。
# 函数用途: 从候选集中为一个稳定 block key 选择显示文案。
def _stable_spinner_choice(key: str, choices: tuple[str, ...]) -> str:
    digest = hashlib.sha256(str(key).encode("utf-8")).digest()
    return choices[int.from_bytes(digest[:4], "big") % len(choices)]


# LLM: glimmer 仅改变一个可见字符的样式，不修改稳定活动文案或任务状态。
# 函数用途: 让工作动词上的高亮逐字移动，使用户能看出界面仍在工作。
def _animated_spinner_word(word: str, spinner_index: int) -> tuple[Fragment, ...]:
    normalized = str(word or "Working")
    highlighted = max(0, int(spinner_index or 0)) % max(1, len(normalized))
    fragments: list[Fragment] = []
    if normalized[:highlighted]:
        fragments.append(("class:tui-thinking", normalized[:highlighted]))
    fragments.append(("class:tui-spinner-highlight", normalized[highlighted : highlighted + 1]))
    if normalized[highlighted + 1 :]:
        fragments.append(("class:tui-thinking", normalized[highlighted + 1 :]))
    return tuple(fragments)


# LLM: background fill 按 terminal display width 补齐，不按 Python len 破坏中文列数。
# 函数用途: 将一行补到精确宽度并保留已有 style fragments。
def _fill_line(line: FormattedLine, width: int, style: str) -> FormattedLine:
    remaining = max(0, int(width) - display_width_fragments(line))
    return (*line, (style, " " * remaining)) if remaining else line


# LLM: fit 仅用于短欢迎元数据；超宽时尾部省略号，路径只展示不做文件访问。
# 函数用途: 截断并按左/中/右对齐补齐到精确列宽。
def _fit_text(text: str, width: int, align: str) -> str:
    width = max(0, int(width))
    fitted = _truncate_text(str(text or ""), width)
    remaining = max(0, width - display_width_text(fitted))
    if align == "center":
        left = remaining // 2
        return " " * left + fitted + " " * (remaining - left)
    if align == "right":
        return " " * remaining + fitted
    return fitted + " " * remaining


# LLM: Single-row panels must not wrap even when a name, localized status, or
# numeric suffix exceeds the terminal. This helper preserves fragment styles and
# handlers while clipping by display columns and adding one visible ellipsis.
# 函数用途: 把已分样式的子代理行裁到终端宽度内，避免中文导致换行或对齐错位。
def _truncate_formatted_line(line: FormattedLine, width: int) -> FormattedLine:
    limit = max(0, int(width or 0))
    if limit <= 0:
        return ()
    if display_width_fragments(line) <= limit:
        return line
    target = max(0, limit - 1)
    used = 0
    rendered: list[Fragment] = []
    ellipsis_style = "class:tui-muted"
    for fragment in line:
        style, text, *tail = fragment
        kept = ""
        for char in str(text or ""):
            char_width = max(0, wcswidth(char))
            if used + char_width > target:
                break
            kept += char
            used += char_width
        if kept:
            rendered.append((style, kept, *tail))
            ellipsis_style = style
        if kept != str(text or ""):
            break
    rendered.append((ellipsis_style, "…"))
    return tuple(rendered)


# LLM: truncate 使用 wcswidth 逐字符累积并为省略号预留一列，避免中日韩字符越过卡片边框。
# 函数用途: 将短展示文本限制到指定终端列宽。
def _truncate_text(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if display_width_text(text) <= width:
        return text
    target = max(0, width - 1)
    result = ""
    for char in text:
        candidate = result + char
        if max(0, wcswidth(candidate)) > target:
            break
        result = candidate
    return result + "…"


__all__ = [
    "TuiBlockRenderCache",
    "TuiRenderCacheStats",
    "TuiRenderContext",
    "TuiRenderFrame",
    "render_tui_context_usage_report",
    "render_tui_snapshot",
    "sanitize_tui_render_frame",
]
