# LLM: 本模块是文本文件工具到富 TUI 的唯一 diff/write 展示构造器；返回值只供 UI 投影，不参与写入、授权、验收或工具成功判断。
# 模块用途: 捕获文件修改当时完整的增删行/写入内容，供不可变展示归档及有界预览。

from __future__ import annotations

import difflib
from collections import Counter
from itertools import groupby
from operator import eq
from pathlib import Path
from typing import Any

# 改动所在一段的行数（新旧合计）与重复行的配对数上限。difflib 的代价随改动处数乘行数增长，重复行还会两两配对：
#   1 MB、6.5 万行相同的文件要比四十多亿次。不超过这两个数时最多几秒，结果与原来逐字节相同。
# measured: 12-22 6.5 万行相同的 1 MB 文件改一处，原来 120 秒没算完，现在 1.0 秒；近 200 万行的 30 MB 文件 3.1 秒。
_DIFF_MAX_LINE_COUNT = 20_000
# measured: 12-22 五百万对相同的行 difflib 要 0.8 秒 CPU；2 万行里每隔一行改一处 7.4 秒。
_DIFF_MAX_PAIR_COUNT = 5_000_000
# 一个文件的差异最多留这么多行给界面和归档；每行一个对象，还要逐行脱敏。
# measured: 12-22 每行连同文字 369 字节，20 万行 70 MB。
_DIFF_MAX_ROWS = 200_000
# 去掉首尾相同部分时每次比较的字符数。
_DIFF_COMPARE_CHARS = 65_536


def _few_line_pairs(left: list[str], right: list[str]) -> bool:
    """Every line is compared with each equal line of the other side; False when that is too many."""
    counts = Counter(left)
    return sum(counts[line] for line in right) <= _DIFF_MAX_PAIR_COUNT


def _can_match_whole(before: str, after: str, left: list[str], right: list[str]) -> bool:
    """True when difflib can compare the complete texts in about a second."""
    if not _few_line_pairs(left, right):
        return False
    if len(left) + len(right) <= _DIFF_MAX_LINE_COUNT:
        return True
    _skipped, old, new = _changed_window(before, after)
    return len(old) + len(new) <= _DIFF_MAX_LINE_COUNT


def _common_prefix_chars(before: str, after: str) -> int:
    """Length of the identical whole lines at the start of both texts."""
    size, start = min(len(before), len(after)), 0
    while start < size and before[start:start + _DIFF_COMPARE_CHARS] == after[start:start + _DIFF_COMPARE_CHARS]:
        start += _DIFF_COMPARE_CHARS
    start = min(start, size)
    while start < size and before[start] == after[start]:
        start += 1
    if start == len(before) == len(after):
        return start
    return before.rfind("\n", 0, start) + 1


def _common_suffix_chars(before: str, after: str, limit: int) -> int:
    """Length of the identical whole lines at the end of both texts, at most `limit`."""
    size = 0
    while size < limit:
        step = min(_DIFF_COMPARE_CHARS, limit - size)
        if before[len(before) - size - step:len(before) - size] != after[len(after) - size - step:len(after) - size]:
            break
        size += step
    while size < limit and before[-size - 1] == after[-size - 1]:
        size += 1
    # 从共同后缀里第一个换行之后算起，保证两边都从整行开始。
    newline = before.find("\n", len(before) - size) if size else -1
    return 0 if newline < 0 else len(before) - newline - 1


# LLM: 首尾相同的整行直接去掉，只留改动所在的一段和两侧各 3 行上下文；行号由调用方加上跳过的行数。
# 函数用途: 从大文件里截出改动所在的行，返回（前面跳过几行, 原来的行, 现在的行）。
def _changed_window(before: str, after: str) -> tuple[int, list[str], list[str]]:
    prefix = _common_prefix_chars(before, after)
    suffix = _common_suffix_chars(before, after, min(len(before), len(after)) - prefix)
    start = prefix
    for _ in range(3):
        start = before.rfind("\n", 0, max(0, start - 1)) + 1
    end = len(before) - suffix
    for _ in range(3):
        newline = before.find("\n", end)
        end = len(before) if newline < 0 else newline + 1
    grown = len(after) - len(before)
    return before.count("\n", 0, start), before[start:end].splitlines(), after[start:end + grown].splitlines()


# LLM: 算得过来就沿原算法比整份文件，结果逐字节不变；重复行太多或改动铺得太开时只看改动所在的一段。那一段仍然太大时：
#   行数没变就逐行对照（整份替换某个词的常见情形），行数变了就算整段替换，不再两两配对。
# 函数用途: 返回（前面跳过几行, 原来的行, 现在的行, 按改动分组的操作）。
def _line_groups(before: str, after: str) -> tuple[int, list[str], list[str], list]:
    skipped, left, right = 0, before.splitlines(), after.splitlines()
    whole = _can_match_whole(before, after, left, right)
    if not whole:
        skipped, left, right = _changed_window(before, after)
    if whole or (len(left) + len(right) <= _DIFF_MAX_LINE_COUNT and _few_line_pairs(left, right)):
        matcher = difflib.SequenceMatcher(None, left, right, autojunk=False)
    else:
        matcher = difflib.SequenceMatcher(None, "", "", autojunk=False)
        matcher.opcodes = _direct_opcodes(left, right)
    return skipped, left, right, list(matcher.get_grouped_opcodes(n=3))


def _direct_opcodes(left: list[str], right: list[str]) -> list[tuple[str, int, int, int, int]]:
    if len(left) != len(right):
        return [("replace", 0, len(left), 0, len(right))]
    opcodes, start = [], 0
    for same, run in groupby(map(eq, left, right)):
        end = start + sum(1 for _ in run)
        opcodes.append(("equal" if same else "replace", start, end, start, end))
        start = end
    return opcodes


# LLM: 与展示使用同一套界限；算得过来时仍按原来的行配对算，回显位置不变。
# 函数用途: 返回新正文里第一处改动所在行的起始字符位置，没有改动时返回 -1。
def first_changed_offset(before: str, after: str) -> int:
    left, right = before.splitlines(True), after.splitlines(True)
    if not _can_match_whole(before, after, left, right):
        return -1 if before == after else _common_prefix_chars(before, after)
    opcodes = difflib.SequenceMatcher(None, left, right, autojunk=False).get_opcodes()
    first = next((opcode for opcode in opcodes if opcode[0] != "equal"), None)
    return -1 if first is None else sum(len(line) for line in right[:first[3]])


# LLM: diff行由before/after结构化比较生成；原始行表完整交给展示归档（超过 _DIFF_MAX_ROWS 的部分记入 hidden_lines），
#   UI预览不能成为历史唯一来源。
# 函数用途: 保存带旧/新行号的完整修改快照，避免后续全展开时内容已经丢失。
def build_text_diff_display(path: str, before: str, after: str) -> dict[str, Any]:
    skipped, before_lines, after_lines, groups = _line_groups(before, after)
    rows: list[dict[str, Any]] = []
    lines_added = 0
    lines_removed = 0
    hidden_lines = 0

    def show(kind: str, lines: list[str], start: int, end: int, *, old: int | None, new: int | None) -> None:
        nonlocal hidden_lines
        shown = min(end, start + max(0, _DIFF_MAX_ROWS - len(rows)))
        hidden_lines += end - shown
        for offset, line in enumerate(lines[start:shown]):
            rows.append(
                {
                    "kind": kind,
                    "old_line": None if old is None else skipped + old + offset + 1,
                    "new_line": None if new is None else skipped + new + offset + 1,
                    "text": line,
                }
            )

    for group in groups:
        first = group[0]
        last = group[-1]
        old_start, old_end = skipped + first[1], skipped + last[2]
        new_start, new_end = skipped + first[3], skipped + last[4]
        rows.append(
            {
                "kind": "header",
                "text": (
                    f"@@ -{_diff_range_start(old_start, old_end)},"
                    f"{old_end - old_start} +{_diff_range_start(new_start, new_end)},"
                    f"{new_end - new_start} @@"
                ),
            }
        )
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                show("context", before_lines, i1, i2, old=i1, new=j1)
                continue
            if tag in {"replace", "delete"}:
                lines_removed += i2 - i1
                show("remove", before_lines, i1, i2, old=i1, new=None)
            if tag in {"replace", "insert"}:
                lines_added += j2 - j1
                show("add", after_lines, j1, j2, old=None, new=j1)
    return {
        "kind": "diff",
        "path": str(path),
        "lines_added": lines_added,
        "lines_removed": lines_removed,
        "lines": rows,
        "hidden_lines": hidden_lines,
    }


# LLM: 写入时捕获完整不可变正文交给展示归档；传输预览预算由公开投影负责，不能提前丢掉历史。
# 函数用途: 保存工具执行当时的完整写入展示；二进制仅展示字节数。
def build_write_display(
    *,
    path: str,
    content: str | None,
    mode: str,
    bytes_written: int,
) -> dict[str, Any]:
    if content is None:
        return {
            "kind": "write",
            "path": str(path),
            "mode": str(mode),
            "bytes": max(0, int(bytes_written or 0)),
            "binary": True,
            "total_lines": 0,
            "lines": [],
            "hidden_lines": 0,
        }
    all_lines = content.splitlines()
    if content and not all_lines:
        all_lines = [content]
    return {
        "kind": "write",
        "path": str(path),
        "mode": str(mode),
        "bytes": max(0, int(bytes_written or 0)),
        "binary": False,
        "total_lines": len(all_lines),
        "lines": all_lines,
        "hidden_lines": 0,
    }


# LLM: 覆盖写 diff 的旧正文只能来自写入前同一路径；不存在、非文件或非 UTF-8 时返回 None 并降级为 write preview，不影响真实写入。
# 函数用途: 尝试读取覆盖前的文本，供整文件重写显示增删差异。
def existing_utf8_text_for_display(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


# LLM: 零长度 unified range 使用前一行位置；此格式只影响展示 header，不改变真实行号字段。
# 函数用途: 把 SequenceMatcher 的零基区间起点转成常见 diff 范围起点。
def _diff_range_start(start: int, end: int) -> int:
    return start if start == end else start + 1


__all__ = [
    "build_text_diff_display",
    "build_write_display",
    "existing_utf8_text_for_display",
    "first_changed_offset",
]
