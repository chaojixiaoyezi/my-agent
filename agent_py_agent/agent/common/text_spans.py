# LLM: 网页、命令和模型写的文件由外部决定内容，常缺结束标记。“开头.*?结尾”这类正则遇到缺口，会从每个开头重新扫到文末；几百 KB 就要
#   几秒到几十分钟。正则一次调用中途没有安全点，无 GIL 的网关一次垃圾回收就让所有用户一起等。这里每一步只往后找，整篇只扫一遍，
#   结果与原正则相同：一个开头后面没有结尾，更靠后的开头也不会有。
# 模块用途: 线性地找出成对的 HTML 元素、去掉标签，以及替换“开头…最近的结尾”的片段。
from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from typing import NamedTuple

_TAG = re.compile(r"<[^>]+>")


# 类用途: 一个成对元素：标签名后的属性原文、里面的内容，以及它在原文里的起止位置。
class Element(NamedTuple):
    attributes: str
    inner: str
    start: int
    end: int


# LLM: kinds 每项是（开头标签名的正则，结束标签的正则），不带重复量词；几种标签按先出现的先算，互不嵌套，与原来的多选一正则一致。
# 函数用途: 按出现顺序给出互不重叠的 <名字 …>…</名字>。
def html_elements(text: str, kinds: tuple[tuple[str, str], ...]) -> Iterator[Element]:
    pairs = [(re.compile(opening, re.IGNORECASE), re.compile(closing, re.IGNORECASE)) for opening, closing in kinds]
    heads = [opening.search(text) for opening, _closing in pairs]
    at = 0
    while True:
        for index, (opening, _closing) in enumerate(pairs):
            if heads[index] is not None and heads[index].start() < at:
                heads[index] = opening.search(text, at)
        found = [(head.start(), index) for index, head in enumerate(heads) if head is not None]
        if not found:
            return
        start, index = min(found)
        inner = text.find(">", heads[index].end()) + 1
        tail = pairs[index][1].search(text, inner) if inner else None
        if tail is None:
            heads[index] = None  # 这种标签后面再没有结尾，不用再找
            continue
        yield Element(text[heads[index].end():inner - 1], text[inner:tail.start()], start, tail.end())
        at = tail.end()


# 函数用途: 去掉所有 <…>；最后一个 > 之后不会再有标签，先切开，满是 < 的文本也只扫一遍。
def strip_tags(text: str, replacement: str) -> str:
    return replace_spans(_TAG, ">", replacement, text)


# LLM: pattern 必须以字面 closing 收尾，且开头部分自己不会往后扫；最后一个 closing 之后不可能有匹配。
# 函数用途: 替换所有“开头…最近的结尾”的片段。
def replace_spans(pattern: re.Pattern[str], closing: str, replacement: str | Callable[[re.Match[str]], str], text: str) -> str:
    head, mark, tail = text.rpartition(closing)
    return pattern.sub(replacement, head + mark) + tail


__all__ = ["Element", "html_elements", "replace_spans", "strip_tags"]
