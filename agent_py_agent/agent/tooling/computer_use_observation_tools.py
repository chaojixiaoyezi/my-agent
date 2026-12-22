# LLM: 屏幕观察两个工具接进 Computer Use 适配器的胶水（J16 片 B）。固定的 MCP SDK 1.13 里 FastMCP/底层 Server 都不能把
#   CallToolResult 原样返回，而观察合同要求失败结果是 isError + structuredContent.my_agent_observation_error{code}，所以这两个
#   工具在底层 Server 的 tools/call 处理器里接管：按名字拦截、读 _meta 里宿主附的观察上下文、自己编码结果；其它工具原样交给
#   FastMCP。FastMCP 侧只用这两个函数的签名和说明生成 tools/list 的 schema，函数体不会被执行（执行到就是接管层没装，抛错让它显形）。
#   只在 OBSERVATION_ENV_FLAG 为 "1" 时注册与接管；mcp 包只在编码/安装时惰性 import，纯逻辑可用假 types 单测。
#   片 G：type_into_candidate 只在后端声明能给控件候选（observer.supports_ui_candidates，结构化能力，不按平台名）时注册；text 必填，
#   按片 D 的自动执行规则（schema 必填项 ⊆ {候选参数}）它在结构上就不会被自动执行。点击之后的失败在错误对象里带 clicked=true。
# 模块用途: 让 observe_window / click_candidate / type_into_candidate 用插件线同一份观察合同说话，又不碰 FastMCP 的私有实现。
# 注意：本模块故意不用 `from __future__ import annotations`——固定的 MCP 1.13 在 add_tool 时对每个参数注解做 issubclass
# 检查，字符串注解会直接 TypeError；所以两个声明函数的注解必须是真实类型对象。可选参数写成 `str = ""`（不写 Optional）：
# FastMCP 会把 Optional 生成 anyOf[string, null]，过不了宿主"候选参数必须是可选的 string"这条声明规则。
import asyncio
import json
import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ..plugin_observation import (
    OBSERVATION_ERROR_KEY,
    OBSERVATION_META_EXTENSION,
    OBSERVATION_SCREENSHOT_META_EXTENSION,
    OBSERVATION_SCREENSHOT_META_VERSION,
)
from .computer_use_profile import (
    OBSERVATION_ENV_FLAG,
    OBSERVE_ONLY_ENV_FLAG,
    observation_tool_description,
)
from .screen_observation import OBSERVATION_SCREENSHOT_KEY, ObservationError

_LOG = logging.getLogger(__name__)

OBSERVATION_TOOL_NAMES = ("observe_window", "click_candidate", "type_into_candidate")
# LLM: 只看档下唯一允许执行的工具名；集中成常量，避免"档位判定"和"目录注册"两处各写一份字面量后走偏。
OBSERVE_ONLY_TOOL_NAME = "observe_window"


# LLM: 一次调用的宿主侧事实：_meta 里的观察上下文、"宿主已取消"的判定、以及本次进程的档位。cancelled 由接管层按协程取消设置，
#   观察核心在拿到锁后、复核完真正点击前各看一次，已取消就零副作用返回；observe_only 是结构化档位（不是从工具名或调用方猜的），
#   摆在上下文里让执行面在同一处拿到"这次允许做什么"，也避免执行函数参数膨胀。
#   want_screenshot 是宿主经 _meta 协商的截图意愿（缺省/旧宿主/坏形状一律 False，从严按不要图），只影响 observe_window 是否生成缩略图。
# 类用途: 观察工具调用的上下文（不是模型参数）。
@dataclass(frozen=True)
class CallContext:
    meta: object = None
    cancelled: Callable[[], bool] = lambda: False
    observe_only: bool = False
    want_screenshot: bool = False


# LLM: 两个标记都是"要装载观察工具"的同源事实：完整档写观察标记，只看档只写只看标记（宿主在只看档不写观察标记）。
#   只看标记本身就意味着要注册观察工具，所以这里认任意一个；否则适配器会一个工具都不注册（真机实测过的接缝）。
#   注册范围仍由 register_observation_tools 按档位收窄（只看档只出 observe_window）。
# 函数用途: 适配器子进程是否应装载屏幕观察工具（完整档或只看档任一标记为 "1"）。
def observation_tools_enabled(environ: Mapping[str, str]) -> bool:
    return any(str(environ.get(flag) or "") == "1"
               for flag in (OBSERVATION_ENV_FLAG, OBSERVE_ONLY_ENV_FLAG))


# LLM: 只看档标记由宿主在"总开关关、只开观察"时写入；适配器据此不装载上游执行器，也不注册上游工具。
#   这是显式档位判定（结构化标记），不是导入失败后的兜底。
# 函数用途: 判定本次适配器进程是否为只看档。
def observe_only_enabled(environ: Mapping[str, str]) -> bool:
    return str(environ.get(OBSERVE_ONLY_ENV_FLAG) or "") == "1"


# LLM: 截图意愿只认宿主 _meta 新扩展键的严格形状（版本匹配且 enabled 为 true）：缺键、旧宿主、版本不符或形状不对
#   一律 False（从严按不要图）；不从模型参数、工具名或正文猜。
# 函数用途: 从 MCP _meta 读取宿主"要不要截图"的结构化决定。
def _screenshot_requested(extra: Mapping[str, object]) -> bool:
    value = extra.get(OBSERVATION_SCREENSHOT_META_EXTENSION)
    if not isinstance(value, Mapping):
        return False
    return value.get("version") == OBSERVATION_SCREENSHOT_META_VERSION and value.get("enabled") is True


# LLM: 只提供 tools/list 的签名与说明；真正执行在 observation_call_handler。
# 函数用途: observe_window 的模型可见声明。
def observe_window(window: str = "") -> dict[str, object]:
    """只读采样一个窗口：不切焦点、不激活、不动鼠标。window 可填：留空（当前最前面的普通窗口）、上一次观察返回的别名 win:…、
    或与窗口标题完全相同的文字（只认唯一匹配；多个同名窗口会报 window_ambiguous 并列出别名；真实标题以 win: 开头的窗口请用别名）。
    找不到时结果里带当前可见窗口清单 windows（别名 + 标题）。结果里的 my_agent_observation 候选只能通过 click_candidate 的 candidate_id 使用；
    没有候选时不会凭空造候选。"""
    raise RuntimeError("observe_window 必须由适配器的观察接管层执行")


# 函数用途: click_candidate 的模型可见声明。
def click_candidate(candidate_id: str = "") -> dict[str, object]:
    """点击上一次 observe_window 给出的候选中心。只接受 candidate_id；点之前按当时快照逐项复核（窗口实例、可见、几何、遮挡、
    区域像素），任一项变了就不点并返回 stale。返回值只证明提交了点击，结果要靠下一次 observe_window 确认。"""
    raise RuntimeError("click_candidate 必须由适配器的观察接管层执行")


# 函数用途: type_into_candidate 的模型可见声明（text 必填，候选参数可选）。
def type_into_candidate(text: str, candidate_id: str = "", clear_existing: bool = False) -> dict[str, object]:
    """往上一次 observe_window 给出的可编辑控件（actions 里有 type_into_candidate 的候选）里输入 text：先点一下让它拿到焦点，
    确认有焦点才输入；clear_existing=true 先全选原有内容再替换（text 为空就是清空）。text 最多 500 个字符，不能有换行、Tab 等
    控制字符（多行文字暂不支持，需要回车请另行按键）。点之前按当时快照复核控件（还在、角色、可用、外框、名称、可编辑），变了就
    不点并返回 stale；点了但控件没拿到焦点返回 focus_not_acquired（已点击、未输入）。返回值只证明提交了输入，不读回内容，结果要靠
    下一次 observe_window 确认。"""
    raise RuntimeError("type_into_candidate 必须由适配器的观察接管层执行")


# LLM: 只看档（observe_only）只注册 observe_window——不交出 click_candidate / type_into_candidate，也没有上游工具；
#   这是档位决定的目录，不是按依赖可用性挑工具。
# 函数用途: 把观察工具的声明注册进 FastMCP（只为 tools/list）；只看档只注册 observe_window，with_typing 才注册 type_into_candidate。
def register_observation_tools(server: Any, *, with_typing: bool, observe_only: bool = False) -> None:
    server.add_tool(observe_window, name="observe_window", description=observation_tool_description("observe_window"))
    if observe_only:
        return
    server.add_tool(click_candidate, name="click_candidate", description=observation_tool_description("click_candidate"))
    if with_typing:
        server.add_tool(type_into_candidate, name="type_into_candidate", description=observation_tool_description("type_into_candidate"))


_PRE_CLICK_OBSERVATION_NEXT_ACTIONS: dict[str, str] = {
    "tool_not_available_in_observe_only": (
        "当前 Computer Use 处于只看档（未触发任何桌面操作）；仅允许调用 observe_window 只读观察，切勿重试点击或输入工具。"
    ),
    "invalid_arguments": (
        "调用参数未通过前置校验（未触发任何桌面操作）；请按工具 Schema 修正参数类型与必填项后再调用，禁止原样重试。"
    ),
    "missing_context": (
        "缺少宿主观察上下文或结构不匹配（未触发任何桌面操作）；请先调用 observe_window 获取当前轮候选后再操作，禁止原样重试。"
    ),
    "clear_unsupported": (
        "当前平台后端不支持自动清空（未触发任何桌面操作）；请设 clear_existing=false 或改用键盘组合键处理，禁止原样重试。"
    ),
    "stale": (
        "候选快照已过期（未触发点击或输入）；请先调用 observe_window 重新采样目标窗口并改用新生成的 candidate_id，禁止原样重试旧候选。"
    ),
    "not_found": (
        "候选编号不存在或不属于当前观察代次（未触发点击或输入）；请先调用 observe_window 获取有效 candidate_id，禁止原样重试。"
    ),
    "window_ambiguous": (
        "存在多个同名可见窗口（未触发任何桌面操作）；请从返回的 windows 清单中选择准确的 win:... 别名填入 window 参数后重新调用 observe_window。"
    ),
    "window_not_found": (
        "未找到匹配的可见窗口（未触发任何桌面操作）；请核对返回的 windows 清单并改用准确的 win:... 别名或留空采样最前窗口，不要原样重试。"
    ),
    "not_viewable": (
        "目标窗口当前不可见或已最小化（未触发任何桌面操作）；若在完整档可先用 list_windows / activate_window 确认窗口状态后再调用 observe_window。"
    ),
    "occluded": (
        "目标窗口被上层窗口遮挡（未触发任何桌面操作）；若在完整档可先调用 activate_window 置前目标窗口后再调用 observe_window。"
    ),
    "screen_locked": (
        "当前屏幕已锁定（未触发任何桌面操作）；请提示用户解锁屏幕后再继续观察，禁止循环重试。"
    ),
    "screen_recording_not_permitted": (
        "缺少系统屏幕录制权限（未触发任何桌面操作）；请提示用户在系统隐私设置中授予屏幕录制权限后再试，禁止循环重试。"
    ),
    "accessibility_not_permitted": (
        "缺少系统辅助功能权限（未触发任何桌面操作）；请提示用户在系统隐私设置中授予辅助功能权限后再试，禁止循环重试。"
    ),
    "ocr_failed": (
        "本次 OCR 未触发桌面修改。请按错误详情检查本机 OCR 引擎或语言包，修复后再调用 observe_window。"
    ),
    "cancelled": (
        "本次观察调用在执行副作用前已取消（未触发任何桌面操作）；请先核对当前任务控制状态，不要自动盲目重放。"
    ),
}
_DEFAULT_OBSERVATION_NEXT_ACTION = (
    "窗口采样或识别失败（未触发桌面修改）；请核对目标窗口是否仍存在且可正常显示后再调用 observe_window，不要原样循环重试。"
)


# 函数用途: 为本地观察适配器错误生成“原因码 + 副作用状态 + 下一步观察建议”三段式结构化事实。
def _observation_error_presentation(exc: ObservationError) -> tuple[str, str, str]:
    if exc.clicked:
        if exc.code == "type_failed":
            return (
                "failed",
                "partial_input_possible",
                "目标控件已发生点击且可能已输入部分字符；禁止原样盲目重发，请先调用 observe_window 核对当前控件文本与焦点状态，再决定是否使用 clear_existing=true 修正输入。",
            )
        return (
            "failed",
            "clicked_before_failure",
            "目标控件已发生点击但后续输入未完成；禁止原样盲目重试，请先调用 observe_window 核对窗口焦点与控件状态后再决定下一步。",
        )
    return (
        "not_started",
        "none",
        _PRE_CLICK_OBSERVATION_NEXT_ACTIONS.get(exc.code, _DEFAULT_OBSERVATION_NEXT_ACTION),
    )


# LLM: 返回 (正文, structuredContent, isError)。观察载荷只进 structuredContent、正文不重复（和 browser-lite 一致）；失败正文带
#   OBSERVATION_<CODE>、副作用状态与下一步建议，structuredContent 带 {my_agent_observation_error: {code, ...details}}（window_not_found /
#   window_ambiguous 的 details 是可见窗口清单 windows 与 truncated），宿主据此提升 stale / not_found，其它码原样给模型。
#   只看档在执行面 fail-closed：context.observe_only 为真时除 observe_window 之外的任何工具名都直接返回结构化错误，不碰 observer
#   的任何方法——tools/list 只列 observe_window 是目录层的收窄，这一层是执行层的兜底，直接点名调用也点不动。
# 函数用途: 执行一个观察工具调用并给出可编码的三元组；context 为 None 表示没有宿主上下文（也不会被取消）。
def call_observation_tool(observer: Any, name: str, arguments: Mapping[str, Any], context: CallContext | None) -> tuple[dict, dict | None, bool]:
    context = context or CallContext()
    try:
        if context.observe_only and name != OBSERVE_ONLY_TOOL_NAME:
            raise ObservationError("tool_not_available_in_observe_only",
                                   f"只看档只提供 {OBSERVE_ONLY_TOOL_NAME}，{name} 不会执行")
        if context.cancelled():
            raise ObservationError("cancelled", "宿主已取消，未执行")
        body, structured = _BRANCHES[name](observer, arguments, context)
    except ObservationError as exc:
        error = {"code": exc.code, **({"clicked": True} if exc.clicked else {}),
                 **{key: value for key, value in exc.details.items() if key not in {"code", "clicked"}}}
        effect_outcome, side_effect, next_action = _observation_error_presentation(exc)
        error_body = {
            "code": "OBSERVATION_" + exc.code.upper(),
            "message": str(exc),
            "effect_outcome": effect_outcome,
            "side_effect": side_effect,
            "next_action": next_action,
            **{
                k: v
                for k, v in error.items()
                if k not in {"code", "effect_outcome", "side_effect", "next_action"}
            },
        }
        return error_body, {OBSERVATION_ERROR_KEY: error}, True
    return body, structured, False


# 函数用途: observe_window 分支：window 是字符串（空 / win: 别名 / 展示标题，解析在 ScreenObserver._target）；正文不重复观察载荷。
def _observe(observer: Any, arguments: Mapping[str, Any], context: CallContext) -> tuple[dict, dict]:
    window = arguments.get("window")
    if window is not None and not isinstance(window, str):
        raise ObservationError("invalid_arguments", "window 必须是字符串")
    result = observer.observe(window or None, want_screenshot=context.want_screenshot)
    return {key: value for key, value in result.items()
            if key not in {"my_agent_observation", OBSERVATION_SCREENSHOT_KEY}}, result


# 函数用途: click_candidate 分支：candidate_id 必须是非空字符串，候选事实只来自 _meta；复核完真正点击前再看一次是否已取消。
def _click(observer: Any, arguments: Mapping[str, Any], context: CallContext) -> tuple[dict, dict]:
    candidate_id = arguments.get("candidate_id")
    if not isinstance(candidate_id, str) or not candidate_id.strip():
        raise ObservationError("invalid_arguments", "candidate_id 必须是非空字符串")
    result = observer.click_candidate(context.meta, cancelled=context.cancelled)
    return result, result


# 函数用途: type_into_candidate 分支：candidate_id 必须是非空字符串；text / clear_existing 的边界由观察核心在任何副作用之前校验。
def _type_into(observer: Any, arguments: Mapping[str, Any], context: CallContext) -> tuple[dict, dict]:
    candidate_id = arguments.get("candidate_id")
    if not isinstance(candidate_id, str) or not candidate_id.strip():
        raise ObservationError("invalid_arguments", "candidate_id 必须是非空字符串")
    result = observer.type_into_candidate(context.meta, arguments.get("text"), arguments.get("clear_existing", False),
                                          cancelled=context.cancelled)
    return result, result


# 工具名 → 处理分支（键与 OBSERVATION_TOOL_NAMES 一致）
_BRANCHES: dict[str, Callable[[Any, Mapping[str, Any], CallContext], tuple[dict, dict]]] = {
    "observe_window": _observe, "click_candidate": _click, "type_into_candidate": _type_into,
}


# LLM: 观察截图是宿主专用数据（structured 的 _observation_screenshot 键）：取出后编码成独立 MCP image 内容块（base64），
#   不重复进正文或 structuredContent；宿主侧再按档案模态决定是否落盘成附件。没有截图时输出与原行为逐字一致。
# 函数用途: 把三元组编码成底层 Server 的 ServerResult(CallToolResult)，观察截图作为独立 image 块。
def encode_call_result(body: dict, structured: dict | None, is_error: bool) -> Any:
    from mcp import types

    content = [types.TextContent(type="text", text=json.dumps(body, ensure_ascii=False))]
    screenshot = structured.pop(OBSERVATION_SCREENSHOT_KEY, None) if isinstance(structured, dict) else None
    if isinstance(screenshot, str) and screenshot:
        content.append(types.ImageContent(type="image", data=screenshot, mimeType="image/png"))
    return types.ServerResult(types.CallToolResult(
        content=content,
        structuredContent=structured, isError=is_error,
    ))


# LLM: 宿主附的 _meta 以 RequestParams.Meta（extra=allow）到达，扩展键在 model_extra 里；没有就按缺上下文处理（由观察核心判定）。
#   采样 + OCR 是阻塞的慢活，放到工作线程里跑并 await：事件循环保持可读，宿主 /stop 发来的 notifications/cancelled 才能被
#   底层 Server 处理（取消这次等待、丢弃结果；线程里的 OCR 跑完自然结束）。同一时刻只跑一次观察（锁），快照环不被并发写。
#   合成交错实测：排进 worker 锁的点击可能在 Task.cancel() 之后、协程收到 CancelledError 之前执行。
#   先在事件循环排队，上一份原 worker 完成才放行；已进入 worker 的调用仍把取消事件交给真正点/输之前的复核。
#   刚轮到、还没交给 worker 时受理的停止，AnyIO 要到下一次让出才投递；提交前查一次，这一瞬间的停止也不会点下去。
#   只看档由环境标记在装配处定死（observe_only 参数），执行面据此拒绝 observe_window 之外的任何工具名：目录层只列一个工具，
#   执行层再兜一道，绕开目录直接点名也不会点到 observer 的点击/输入。
# 函数用途: 生成底层 tools/call 处理器：观察工具自己处理，其余交给原处理器；只看档下非 observe_window 一律结构化拒绝。
def observation_call_handler(delegate: Callable[[Any], Any], observer: Any, *,
                             observe_only: bool = False) -> Callable[[Any], Any]:
    from anyio.lowlevel import checkpoint_if_cancelled

    gate = asyncio.Lock()

    def run(name: str, arguments: dict, context: CallContext) -> tuple[dict, dict | None, bool]:
        return call_observation_tool(observer, name, arguments, context)

    async def handler(request: Any) -> Any:
        params = request.params
        if params.name not in OBSERVATION_TOOL_NAMES:
            return await delegate(request)
        extra = getattr(getattr(params, "meta", None), "model_extra", None) or {}
        cancelled = threading.Event()
        context = CallContext(meta=extra.get(OBSERVATION_META_EXTENSION), cancelled=cancelled.is_set, observe_only=observe_only,
                              want_screenshot=_screenshot_requested(extra))
        def finished(done: asyncio.Future) -> None:
            gate.release()
            # 已停止的请求没人再取结果；异常在这里连同工具名记下，不留成无归属的 Future 警告。
            if cancelled.is_set() and not done.cancelled() and (error := done.exception()) is not None:
                _LOG.warning("OBSERVATION_FAILED_AFTER_STOP tool=%s error_type=%s", params.name, type(error).__name__, exc_info=error)

        await gate.acquire()
        try:
            await checkpoint_if_cancelled()
            work = asyncio.get_running_loop().run_in_executor(None, run, params.name, dict(params.arguments or {}), context)
        except BaseException:
            gate.release()
            raise
        work.add_done_callback(finished)
        try:
            body, structured, is_error = await asyncio.shield(work)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return encode_call_result(body, structured, is_error)

    return handler


# 函数用途: 把观察接管层装到底层 Server 的 tools/call 处理器上（原处理器成为 delegate）。
# LLM: 只看档标记在这里同样定死执行面（observe_only 透传到接管层），这样档位只有一个来源：装配处的环境标记。
# 函数用途: 把观察接管层装到底层 Server 的 tools/call 处理器上（原处理器成为 delegate）。
def install_observation_handler(low_server: Any, observer: Any, *, observe_only: bool = False) -> None:
    from mcp import types

    delegate = low_server.request_handlers[types.CallToolRequest]
    low_server.request_handlers[types.CallToolRequest] = observation_call_handler(
        delegate, observer, observe_only=observe_only)


# LLM: 适配器进程的唯一装配入口（stdio 收发留在 computer_use_server.serve）：底层 Server 的 list_tools / call_tool 直接绑 FastMCP
#   的公开协程；观察标记为 "1" 时才调用 observer_factory（构造不碰屏幕）、按档位与后端能力注册观察工具并装接管层。标记关着时
#   tools/list 与只有上游工具时逐字节一致，tools/call 处理器就是原 delegate——"关时工具目录不变"靠这里保证。
#   只看档下 FastMCP 里既没有上游工具也没有点击工具（上游由 serve 决定不装载），注册完 observe_window 就够；同一个档位判定
#   也交给接管层，执行面只放行 observe_window，目录被绕开时同样拒绝。
# 函数用途: 按环境标记装配底层 Server。
def build_adapter_server(fastmcp: Any, environ: Mapping[str, str], observer_factory: Callable[[], Any]) -> Any:
    from mcp.server.lowlevel import Server

    low = Server(fastmcp.name)
    low.list_tools()(fastmcp.list_tools)
    low.call_tool(validate_input=False)(fastmcp.call_tool)
    if observation_tools_enabled(environ):
        observer = observer_factory()
        observe_only = observe_only_enabled(environ)
        register_observation_tools(fastmcp, with_typing=observer.supports_ui_candidates, observe_only=observe_only)
        install_observation_handler(low, observer, observe_only=observe_only)
    return low


__all__ = [
    "OBSERVATION_TOOL_NAMES", "OBSERVE_ONLY_TOOL_NAME", "CallContext", "build_adapter_server", "call_observation_tool", "click_candidate",
    "encode_call_result",
    "install_observation_handler",
    "observation_call_handler", "observation_tools_enabled", "observe_only_enabled", "observe_window", "register_observation_tools",
    "type_into_candidate",
]
