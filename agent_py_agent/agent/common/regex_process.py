# LLM: 外来正则（模型、插件或合同给的）只在这里的子进程执行，不进网关的 re 引擎。re 的一次调用中途不到安全点：无 GIL 的网关
#   一次垃圾回收要等所有线程停下，一条慢正则就让全部用户停住，取消和时限也够不着它。子进程可以直接结束；同一解释器、同一 re，
#   命中规则不变。调用方负责时限、取消和收口，这里不设第二套时限。
# 模块用途: 用一个可随时结束的子进程，逐条判断文本是否命中一条外来正则。
from __future__ import annotations

import re
import struct
import subprocess
import sys

from .process_spawn import spawn_popen

# 子进程先整批读完再逐条回答，每条一个字节且立刻写出：中途被结束时，已写出的都是算完的；两边不会互相等对方腾出管道。
_CHILD = """
import re, struct, sys
read, write = sys.stdin.buffer.read, sys.stdout.buffer.raw.write
flags, size = struct.unpack("!II", read(8))
search = re.compile(read(size).decode("utf-8", "surrogatepass"), flags).search
while head := read(4):
    sizes = struct.unpack(f"!{int.from_bytes(head)}I", read(4 * int.from_bytes(head)))
    body, start = read(sum(sizes)), 0
    for size in sizes:
        write(b"1" if search(body[start:start + size].decode("utf-8", "surrogatepass")) else b"0")
        start += size
"""


# 类用途: 一条外来正则的执行进程，由调用方启动、限时和收口。
class RegexProcess:
    # 函数用途: 启动子进程并交给它已在宿主校验过语法的正则。
    def __init__(self, regex: re.Pattern[str]) -> None:
        self.process: subprocess.Popen[bytes] = spawn_popen(
            [sys.executable, "-I", "-S", "-B", "-c", _CHILD],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
        )
        pattern = regex.pattern.encode("utf-8", "surrogatepass")
        self._head = struct.pack("!II", regex.flags, len(pattern)) + pattern

    # 函数用途: 按序给出每条文本是否命中；进程中途结束时只给出已经算完的前几条。
    def search(self, texts: list[str]) -> list[bool]:
        rows = [text.encode("utf-8", "surrogatepass") for text in texts]
        rest = memoryview(b"".join((self._head, struct.pack(f"!{len(rows) + 1}I", len(rows), *map(len, rows)), *rows)))
        self._head = b""
        try:
            while rest:
                rest = rest[self.process.stdin.write(rest):]
        # absent: 子进程已按时限或取消结束，这一批一条也没有开始算，答案就是空的。
        except BrokenPipeError:
            return []
        answers = bytearray()
        while len(answers) < len(rows) and (part := self.process.stdout.read(65536)):
            answers += part
        return [answer == 0x31 for answer in answers]


__all__ = ["RegexProcess"]
