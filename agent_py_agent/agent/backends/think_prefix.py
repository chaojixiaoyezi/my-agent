"""分流供应商返回的思考标签与可见正文。"""
from __future__ import annotations

import re

_EMPTY_THINK_OPEN = "<think>"
_EMPTY_THINK_CLOSE = "</think>"
_THINK_TAG_RE = re.compile(r"</?think>")
_MARKDOWN_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


class _TrailingThinkCloseStripper:
    """延迟尚可能成为孤立结束标记的末行，普通正文立即向下游流动。"""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._pending = self._probe = self._head = self._tag_tail = self._cr = ""
        self._body = self._holding_marker = False
        self._fence = ""
        self._think_depth = 0

    def _observe_line(self, text: str, separator: str) -> None:
        self._head += text[:max(0, self._limit - len(self._head))]
        if not self._fence:
            source = self._tag_tail + text
            for match in _THINK_TAG_RE.finditer(source):
                if match.end() > len(self._tag_tail):
                    self._think_depth = max(0, self._think_depth + (1 if match[0] == _EMPTY_THINK_OPEN else -1))
            self._tag_tail = source[-(len(_EMPTY_THINK_CLOSE) - 1):]
        if separator:
            fence = _MARKDOWN_FENCE_RE.match(self._head)
            if fence:
                marker = fence[1]
                rest = self._head[fence.end():]
                if not self._fence and (marker[0] == "~" or "`" not in rest):
                    self._fence = marker
                elif (self._fence and marker.startswith(self._fence) and not rest.strip()
                      and len(self._head) < self._limit):
                    self._fence = ""
            self._head = self._tag_tail = ""

    def _marker_shape(self, text: str) -> tuple[bool, bool]:
        if self._fence or self._think_depth or text.startswith(("    ", "\t")):
            return False, False
        probe = text.lstrip(" ")
        complete = probe.startswith(_EMPTY_THINK_CLOSE) and not probe[len(_EMPTY_THINK_CLOSE):].strip(" \t")
        return complete or _EMPTY_THINK_CLOSE.startswith(probe), complete

    def _line_piece(self, text: str, separator: str) -> str:
        if self._body:
            self._observe_line(text, separator)
            if separator:
                self._pending, self._body = separator, False
            return text
        text = self._probe + text
        self._probe = ""
        possible, complete = self._marker_shape(text)
        blank_after = self._holding_marker and not text.strip(" \t")
        fits = len(self._pending) + len(text) + len(separator) <= self._limit
        if fits and (possible or blank_after) and not separator:
            self._probe = text
            return ""
        if fits and separator and (complete or blank_after):
            if complete and self._holding_marker:
                # 前一个标记已处在正文中，只延迟新末行。
                emitted, self._pending = self._pending, ""
            else:
                emitted = ""
            self._pending += text + separator
            self._holding_marker = True
            return emitted
        emitted = self._pending + text
        self._pending = separator
        self._holding_marker = False
        self._body = not separator
        self._observe_line(text, separator)
        return emitted

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        chunk = self._cr + chunk
        self._cr = "\r" if chunk.endswith("\r") else ""
        if self._cr:
            chunk = chunk[:-1]
        parts = chunk.split("\n")
        output = []
        for part in parts[:-1]:
            if part.endswith("\r"):
                output.append(self._line_piece(part[:-1], "\r\n"))
            else:
                output.append(self._line_piece(part, "\n"))
        if parts[-1]:
            output.append(self._line_piece(parts[-1], ""))
        return "".join(output)

    def finish(self) -> str:
        _, complete = self._marker_shape(self._probe)
        if complete:
            return self._pending if self._holding_marker else ""
        if self._holding_marker and not self._probe.strip(" \t"):
            return ""
        return self._pending + self._probe + self._cr


class ThinkPrefixSplitter:
    """将开头的思考块与正文分流，保留正文中的标签。"""

    _STATE_LEADING_WS = 0
    _STATE_MATCH_OPEN = 1
    _STATE_INSIDE_WS = 2
    _STATE_MATCH_CLOSE = 3
    _STATE_TRAILING_WS = 4
    _STATE_PASSTHROUGH = 5
    _STATE_INSIDE_THINK = 6
    # 固定前瞻缓冲上限（字符数），防止超长前导空白导致无界内存增长。
    _MAX_BUFFER_CHARS = 4096

    def __init__(self, *, extract_inline: bool = True) -> None:
        self._state = self._STATE_LEADING_WS
        self._buf = ""
        self._tag_pos = 0
        self._tail = _TrailingThinkCloseStripper(self._MAX_BUFFER_CHARS)
        self._extract_inline = extract_inline
        self._inline_tail = ""
        self._inline_whitespace: list[str] = []
        self._has_inline_thought = False

    def _flush_passthrough(self, tail: str) -> str:
        emitted = self._buf + tail
        self._buf = ""
        self._state = self._STATE_PASSTHROUGH
        return emitted

    def _consume_ws_before(self, chunk: str, pos: int, n: int, next_state: int) -> tuple[str | None, int]:
        start = pos
        while pos < n and chunk[pos].isspace():
            pos += 1
        ws = chunk[start:pos]
        if len(self._buf) + len(ws) > self._MAX_BUFFER_CHARS:
            return self._flush_passthrough(chunk[start:]), pos
        self._buf += ws
        if pos >= n:
            return "", pos
        if chunk[pos] != "<":
            return self._flush_passthrough(chunk[pos:]), pos
        self._state = next_state
        self._tag_pos = 0
        return None, pos

    def _consume_tag(self, chunk: str, pos: int, n: int, tag: str, next_state: int) -> tuple[str | None, int]:
        need = len(tag) - self._tag_pos
        take = min(need, n - pos)
        seg = chunk[pos : pos + take]
        if seg != tag[self._tag_pos : self._tag_pos + take]:
            return self._flush_passthrough(chunk[pos:]), pos
        if len(self._buf) + take > self._MAX_BUFFER_CHARS:
            return self._flush_passthrough(chunk[pos:]), pos
        self._buf += seg
        self._tag_pos += take
        pos += take
        if self._tag_pos == len(tag):
            if next_state in (self._STATE_TRAILING_WS, self._STATE_INSIDE_THINK):
                self._buf = ""
            self._state = next_state
        return None, pos

    def _inline_thought(self, text: str) -> str:
        if self._has_inline_thought:
            return text
        if not text.strip():
            if text:
                self._inline_whitespace.append(text)
            return ""
        self._has_inline_thought = True
        self._inline_whitespace.append(text)
        thought = "".join(self._inline_whitespace)
        self._inline_whitespace.clear()
        return thought

    def _consume_inline(self, chunk: str) -> tuple[str, str]:
        text = self._inline_tail + chunk
        before, close, after = text.partition(_EMPTY_THINK_CLOSE)
        self._inline_tail = ""
        if close:
            thought = self._inline_thought(before)
            self._inline_whitespace.clear()
            visible = after.lstrip()
            self._state = self._STATE_PASSTHROUGH if visible else self._STATE_TRAILING_WS
            return thought, visible
        # 只保留可能与下一帧拼成结束标签的短后缀。
        start = text.rfind("<", max(0, len(text) - len(_EMPTY_THINK_CLOSE) + 1))
        if start >= 0 and _EMPTY_THINK_CLOSE.startswith(text[start:]):
            self._inline_tail = text[start:]
            text = text[:start]
        return self._inline_thought(text), ""

    def split(self, chunk: str) -> tuple[str, str]:
        thinking, visible = self._split_prefix(chunk)
        return thinking, self._tail.feed(visible)

    def _split_prefix(self, chunk: str) -> tuple[str, str]:
        if not chunk:
            return "", ""
        if self._state == self._STATE_PASSTHROUGH:
            return "", chunk
        pos = 0
        n = len(chunk)
        while pos < n:
            state = self._state
            if state == self._STATE_PASSTHROUGH:
                return "", chunk[pos:]
            if state == self._STATE_INSIDE_THINK:
                return self._consume_inline(chunk[pos:])
            if state == self._STATE_TRAILING_WS:
                while pos < n and chunk[pos].isspace():
                    pos += 1
                if pos >= n:
                    return "", ""
                self._state = self._STATE_PASSTHROUGH
                return "", chunk[pos:]
            if state == self._STATE_LEADING_WS:
                out, pos = self._consume_ws_before(chunk, pos, n, self._STATE_MATCH_OPEN)
            elif state == self._STATE_MATCH_OPEN:
                next_state = self._STATE_INSIDE_THINK if self._extract_inline else self._STATE_INSIDE_WS
                out, pos = self._consume_tag(chunk, pos, n, _EMPTY_THINK_OPEN, next_state)
            elif state == self._STATE_INSIDE_WS:
                out, pos = self._consume_ws_before(chunk, pos, n, self._STATE_MATCH_CLOSE)
            else:
                out, pos = self._consume_tag(chunk, pos, n, _EMPTY_THINK_CLOSE, self._STATE_TRAILING_WS)
            if out is not None:
                return "", out
        return "", ""

    def finish_split(self) -> tuple[str, str]:
        """刷新保留内容，未闭合思考块仍走思考通道。"""
        if self._state == self._STATE_INSIDE_THINK:
            thought = self._inline_thought(self._inline_tail)
            self._inline_whitespace.clear()
            return thought, self._tail.finish()
        prefix_tail = ""
        if self._state in (
            self._STATE_LEADING_WS,
            self._STATE_MATCH_OPEN,
            self._STATE_INSIDE_WS,
            self._STATE_MATCH_CLOSE,
        ):
            prefix_tail = self._flush_passthrough("")
        return "", self._tail.feed(prefix_tail) + self._tail.finish()


class EmptyThinkPrefixStripper(ThinkPrefixSplitter):
    """只移除开头的空思考块与独占末行的孤立结束标签。"""

    def __init__(self) -> None:
        ThinkPrefixSplitter.__init__(self, extract_inline=False)

    def feed(self, chunk: str) -> str:
        return self.split(chunk)[1]

    def finish(self) -> str:
        return self.finish_split()[1]


# LLM: 与流式 EmptyThinkPrefixStripper 共享完全相同的判定边界，避免流式与非流式口径漂移。
# 函数用途: 净化完整回复的空思考标签对或孤立末行，保留其它正文。
def strip_empty_think_prefix(text: str) -> str:
    """去掉开头空标签对和独占末行的孤立结束标签。"""
    if not text or _EMPTY_THINK_CLOSE not in text:
        return text
    stripper = EmptyThinkPrefixStripper()
    return stripper.feed(text) + stripper.finish()
