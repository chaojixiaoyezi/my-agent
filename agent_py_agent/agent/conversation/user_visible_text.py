from __future__ import annotations

"""Keep model/runtime protocols out of text delivered to users.

The model-facing tool protocol has more than one wire spelling.  Besides the
canonical bracket/native forms, open models can downgrade tool calls to XML
or emit a tool name as the XML element itself.  Every user-facing channel must
use this module instead of maintaining a channel-specific deny list.
"""

import re
from dataclasses import dataclass

# LLM: “以这个标记开头的整行才是内部协议”的行首标记。必须按结构化形状匹配：行首（允许缩进）+
#   完整标签 + 标签后是行尾或空白。禁止退回“文本里出现该子串就算”的写法——普通代码里的
#   [run_id]、items[subagent_id]、calls[tool_call_index] 都是合法文本，不是协议。
# 常量用途: 声明会独占整行开头的内部协议标记（闭合/开标签成对出现时由块正则先处理）。
_LINE_LEADING_MARKERS = (
    "[natural-user-reply]",
    "[main_agent_",
    "[/main_agent_",
    "[run_",
    "[/run_",
    "[subagent_",
    "[/subagent_",
    # 宿主真实生成的整行运行/结果标记（context_pressure、subagents/parsing 里的全大写形态）
    # 由下面的 re.IGNORECASE 覆盖，不再单独列大写条目——大小写只有一个口径。
    "[run_context_pressure]",
    "[subagent_result]",
    "[/subagent_result]",
    "[subagent_call]",
    "[/subagent_call]",
    "[subagent_status]",
    "[/subagent_status]",
    "【逐条结论|",
)
# LLM: 括号类工具标记只在【行首】且后接闭合 ] 时算协议；标签名精确匹配，不做前缀/模糊匹配。
#   这样 <tool_call> 这类 XML 仍走各自块正则，而正文里的 [tool_call_index] 不会被误判。
_LINE_LEADING_TOOL_MARKERS = (
    "[tool_call]",
    "[/tool_call]",
    "[tool_result]",
    "[/tool_result]",
)
# LLM: XML 形态的工具标记（含属性/闭合标签）只按行首前缀认；它们由各自的成对块正则处理，
#   这里兜的是“块正则没覆盖到、但明显是协议开头”的残片。
_LINE_LEADING_XML_MARKERS = (
    "<tool_call",
    "</tool_call",
    "<tool_use",
    "</tool_use",
    "<tool_result",
    "</tool_result",
    "<function_call",
    "</function_call",
    "<function",
    "</function",
    "<function_response",
    "</function_response",
    "<minimax:tool_call",
    "</minimax:tool_call",
)
# LLM: 行首协议标记的唯一判定。分三种形状，都用 re.escape 精确匹配，不做模糊规则：
#   ① 前缀类标记（运行/子代理标签）——行首出现即协议，后面可跟标签名、可继续跟本行正文；
#   ② 完整方括号标签（工具调用/结果）——必须本行只剩空白才算协议，防止把行内提及当块首；
#   ③ XML 形态标记——按行首前缀认，属性/闭合由行内余下内容承担。
#   统一带 re.IGNORECASE：模型确实会输出全大写或大小写混写的标记（方括号工具块正则本来也是
#   大小写不敏感），只用小写口径会让大写真标记漏给用户；结构判定（行首、独占一行、成对闭标签）
#   不因大小写放宽。开放世界里除这些已知协议外，其余方括号文本一律当正文。
_LINE_LEADING_MARKER_RE = re.compile(
    r"(?m)^[ \t]*(?:"
    + "|".join(re.escape(marker) for marker in _LINE_LEADING_MARKERS)
    + r"|(?:"
    + "|".join(re.escape(marker) for marker in _LINE_LEADING_TOOL_MARKERS)
    + r")[ \t]*(?:\r?$|\r?\n)"
    + r"|(?:"
    + "|".join(re.escape(marker) for marker in _LINE_LEADING_XML_MARKERS)
    + r")"
    + r"[^\r\n]*(?:\r?$|\r?\n)"
    + r")",
    re.IGNORECASE,
)

# LLM: 方括号工具块只在【行首开标签 + 成对闭标签】时算协议；缺闭标签的旧写法会把正文里单独
#   提到的一个开标签当成块首、把后面整段吞掉（本轮误判同类）。开闭标签同在一行或跨行都算。
#   闭标签后的换行只向前看、不吃掉：块前块后的段落之间保留原来的空行，与旧投影的排版一致。
#   只用于最后一个闭标签之前的文字（见 bracket_tool_block_spans）。
# 常量用途: 匹配以行首工具调用/结果开标签开始、到成对闭标签为止的整段。
_BRACKET_TOOL_CLOSE = r"\[/TOOL_(?:CALL|RESULT)\][ \t]*(?=\r?\n|\Z)"
_BRACKET_TOOL_CLOSE_RE = re.compile(_BRACKET_TOOL_CLOSE, re.IGNORECASE)
_BRACKET_TOOL_BLOCK_RE = re.compile(
    r"(?m)^[ \t]*\[TOOL_(?:CALL|RESULT)\].*?" + _BRACKET_TOOL_CLOSE,
    re.IGNORECASE | re.DOTALL,
)
_FENCED_TOOL_BLOCK_RE = re.compile(
    r"^[ \t]*(?:`{3,}|~{3,})[ \t]*"
    r"(?:tool[ _-]*(?:calls?|results?|outputs?)|function[ _-]*(?:calls?|responses?))"
    r"[^\r\n]*(?:\r?\n|\Z).*?"
    r"(?:^[ \t]*(?:`{3,}|~{3,})[ \t]*(?:\r?\n|\Z)|\Z)",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)
# 下面几条只认开标签的名字；">" 与闭标签由 tag_block_spans 顺着往后找，每段文字只看固定次数。
_XML_TOOL_OPEN_RE = re.compile(
    r"<(?P<tag>tool_calls?|tool_results?|function_calls?|function_responses?|function)\b",
    re.IGNORECASE,
)
_UNCLOSED_XML_TOOL_OPEN_RE = re.compile(
    r"<(?P<tag>tool_calls?|tool_results?|function_calls?|function_responses?)\b",
    re.IGNORECASE,
)
_BARE_FUNCTION_BLOCK_RE = re.compile(
    r"<function\s*=\s*['\"]?[A-Za-z_][A-Za-z0-9_.:-]{0,119}['\"]?\s*>"
    r".*?(?:</function\s*>|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_PLAIN_TEXT_TOOL_LINE_RE = re.compile(
    r"(?im)^[ \t]*\[tool:[A-Za-z_][A-Za-z0-9_.:-]{0,119}\][^\r\n]*(?:\r?\n|\Z)"
)
_DIRECT_XML_TOOL_TAG = r"<(?P<tag>[a-z][a-z0-9]*(?:[_:][a-z0-9]+)+)\b"
_DIRECT_XML_TOOL_TAG_RE = re.compile(_DIRECT_XML_TOOL_TAG, re.IGNORECASE)
_DIRECT_XML_TOOL_OPEN_RE = re.compile(r"(?im)^[ \t]*" + _DIRECT_XML_TOOL_TAG)
_MEMORY_CONTEXT_OPEN_RE = re.compile(r"<(?P<tag>memory-context)\b", re.IGNORECASE)
_NODE_MARKER_LINE = (
    r"\[节点:[A-Za-z0-9_.-]+(?::[A-Za-z0-9_.-]+)+:[0-9]+:[a-fA-F0-9]{32}\]"
    r"[ \t]*(?:\r?\n|\Z)"
)
_NODE_MARKER_LINE_RE = re.compile(_NODE_MARKER_LINE)
_NODE_MARKER_OR_FENCE_RE = re.compile(
    r"(?m)^ {0,3}(?:(?P<fence>`{3,}|~{3,})(?P<info>[^\r\n]*)|" + _NODE_MARKER_LINE + r")"
)


@dataclass(frozen=True)
class UserVisibleTextSanitization:
    content: str
    removed_protocol: bool = False


def sanitize_user_visible_text(content: object) -> UserVisibleTextSanitization:
    """Remove internal/tool envelopes while preserving surrounding model prose."""
    text, removed_node = _strip_node_marker_lines(str(content or ""))
    cleaned = text.strip()
    if not cleaned:
        return UserVisibleTextSanitization(content="", removed_protocol=removed_node)

    removed = False
    for strip in (
        lambda value: _without_spans(value, tag_block_spans(value, _MEMORY_CONTEXT_OPEN_RE, unclosed_to_end=True)),
        lambda value: _FENCED_TOOL_BLOCK_RE.subn("", value),
        lambda value: _without_spans(value, bracket_tool_block_spans(value)),
        lambda value: _without_spans(value, tag_block_spans(value, _XML_TOOL_OPEN_RE, unclosed_to_end=False)),
        _cut_unclosed_xml_tool_block,
        lambda value: _BARE_FUNCTION_BLOCK_RE.subn("", value),
        lambda value: _PLAIN_TEXT_TOOL_LINE_RE.subn("", value),
        _strip_direct_xml_tool_blocks,
    ):
        cleaned, count = strip(cleaned)
        removed = removed or count > 0

    # 只认“独占一行的内部协议标记”：命中处及其所在行起整段截断，与旧行为的剥离范围一致，
    # 但不再把 `self._run_cache[run_id] = ...` 这类含 [run_ 子串的正文误当协议。
    match = _LINE_LEADING_MARKER_RE.search(cleaned)
    if match is not None:
        cleaned = cleaned[: match.start()]
        removed = True

    if removed:
        # 只从一段空白的开头起找；否则行中间的长空白会从每个空格重扫一遍。
        cleaned = re.sub(r"(?<![ \t])[ \t]+(?=\r?$)", "", cleaned, flags=re.MULTILINE)
        cleaned = re.sub(r"(?:\r?\n){3,}", "\n\n", cleaned)
    cleaned = cleaned.strip()
    if _NODE_MARKER_LINE_RE.match(cleaned):
        # 再次经过通道投影时，开头的合法缩进代码仍需保留其 Markdown 形状。
        indent = text[:len(text) - len(text.lstrip())].rsplit("\n", 1)[-1]
        if not indent.strip(" \t") and len(indent.expandtabs(4)) >= 4:
            cleaned = indent + cleaned
    return UserVisibleTextSanitization(content=cleaned, removed_protocol=removed or removed_node)


def _strip_node_marker_lines(text: str) -> tuple[str, bool]:
    """只隐藏形状完整的独立宿主节点行，保留前后正文和 Markdown 示例。"""
    if "[节点:" not in text:
        return text, False
    fence = ""
    kept = []
    cursor = 0
    for match in _NODE_MARKER_OR_FENCE_RE.finditer(text):
        if marker := match["fence"]:
            info = match["info"]
            if not fence and (marker[0] == "~" or "`" not in info):
                fence = marker
            elif fence and marker.startswith(fence) and not info.strip():
                fence = ""
        elif not fence:
            kept.append(text[cursor:match.start()])
            cursor = match.end()
    if not cursor:
        return text, False
    kept.append(text[cursor:])
    return "".join(kept), True


# LLM: 模型答案可长达约 1 MB，也会反复吐同一个开标签或在闭标签前被截断。用一条正则匹配"开标签…闭标签"时，每个配不上的
#   开标签都会扫到文末（平方级，方括号块原来是立方级：12,000 个字符 2.7 秒）；无 GIL 的解释器里一次正则调用不返回，
#   下一次垃圾回收就停住整个 Gateway 的线程。所以这里先定位标签再配对，配不上的结论只查一次。
#   流式切点（gateway_parts/progress_text_delta）用同一组区间，不另写一套协议语法。
# 函数用途: 找出 <tag …>…</tag> 整块的区间；unclosed_to_end 为真时，没有闭标签的块算到文末，否则不算块。
def tag_block_spans(text: str, opening_re: re.Pattern[str], *, unclosed_to_end: bool) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    unclosed: set[str] = set()
    cursor = tag_end = 0
    for opening in opening_re.finditer(text):
        tag = opening["tag"].lower()
        if opening.start() < cursor or tag in unclosed:
            continue
        if tag_end <= opening.end():
            tag_end = text.find(">", opening.end()) + 1
            if not tag_end:
                break
        close = re.compile(rf"</{tag}\s*>", re.IGNORECASE).search(text, tag_end)
        if close is None and not unclosed_to_end:
            unclosed.add(tag)
            continue
        cursor = len(text) if close is None else close.end()
        spans.append((opening.start(), cursor))
    return spans


# 函数用途: 找出行首 [TOOL_CALL]…[/TOOL_CALL] 整块的区间；最后一个闭标签之后不可能再有块结束，所以只看它之前。
def bracket_tool_block_spans(text: str) -> list[tuple[int, int]]:
    end = max((close.end() for close in _BRACKET_TOOL_CLOSE_RE.finditer(text)), default=0)
    return [block.span() for block in _BRACKET_TOOL_BLOCK_RE.finditer(text, 0, end)]


# 函数用途: 返回第一个写完了开标签（后面还有 ">"）的位置，没有则返回 -1。
def first_open_tag(text: str, opening_re: re.Pattern[str]) -> int:
    opening = opening_re.search(text)
    return -1 if opening is None or text.find(">", opening.end()) < 0 else opening.start()


def _without_spans(text: str, spans: list[tuple[int, int]]) -> tuple[str, int]:
    kept, cursor = [], 0
    for start, end in spans:
        kept.append(text[cursor:start])
        cursor = end
    return "".join((*kept, text[cursor:])), len(spans)


def _cut_unclosed_xml_tool_block(text: str) -> tuple[str, int]:
    """Drop everything from the first tool element that is still there after the paired ones were removed."""
    start = first_open_tag(text, _UNCLOSED_XML_TOOL_OPEN_RE)
    return (text, 0) if start < 0 else (text[:start], 1)


def _strip_direct_xml_tool_blocks(text: str) -> tuple[str, int]:
    """Strip standalone ``<tool_name>...</tool_name>`` model downgrades.

    A colon/underscore in a line-leading element name distinguishes these
    model protocol envelopes from ordinary HTML.  A missing close tag consumes
    the remaining text so truncated tool arguments cannot reach an IM.
    """
    kept, cursor, count = [], 0, 0
    opening = _DIRECT_XML_TOOL_OPEN_RE.search(text)
    while opening is not None:
        tag_end = text.find(">", opening.end()) + 1
        if not tag_end:
            break
        close = re.compile(rf"</{re.escape(opening['tag'])}\s*>", re.IGNORECASE).search(text, tag_end)
        kept.append(text[cursor:opening.start()])
        cursor = len(text) if close is None else close.end()
        while cursor < len(text) and text[cursor] in " \t\r\n":
            cursor += 1
        count += 1
        # 被删的块从行首开始，紧跟其后的文字现在就在行首。
        opening = _DIRECT_XML_TOOL_TAG_RE.match(text, cursor) or _DIRECT_XML_TOOL_OPEN_RE.search(text, cursor)
    return "".join((*kept, text[cursor:])), count


__all__ = [
    "UserVisibleTextSanitization",
    "sanitize_user_visible_text",
]
