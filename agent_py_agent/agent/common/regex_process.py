# LLM: 外来正则（模型、插件或合同给的）只在这里的子进程执行，不进网关的 re 引擎。re 的一次调用中途不到安全点：无 GIL 的网关
#   一次垃圾回收要等所有线程停下，一条慢正则就让全部用户停住，取消和时限也够不着它。子进程可以直接结束；同一解释器、同一 re，
#   命中规则不变。RegexProcess 的调用方负责时限、取消和收口；只判断一个值时用 finds_foreign_pattern，它自带时限。
# 模块用途: 用一个可随时结束的子进程，逐条判断文本是否命中一条外来正则。
from __future__ import annotations

import re
import struct
import subprocess
import sys

from .process_spawn import spawn_popen

# 子进程先整批读完再逐条回答，每条一个字节且立刻写出：中途被结束时，已写出的都是算完的；两边不会互相等对方腾出管道。
# 平时由调用方按时限结束它；宿主进程被强杀或正好退出时没有人再来，算不完的正则会一直占满一个核，所以它自己也限 CPU 时间（Windows 没有这个限制）。
_CHILD = """
import re, struct, sys
if sys.platform != "win32":
    import resource
    resource.setrlimit(resource.RLIMIT_CPU, (int(sys.argv[1]), int(sys.argv[1])))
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
            [sys.executable, "-I", "-S", "-B", "-c", _CHILD, str(int(2 * _JUDGE_SECONDS))],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
        )
        pattern = regex.pattern.encode("utf-8", "surrogatepass")
        self._head = struct.pack("!II", regex.flags, len(pattern)) + pattern

    # 函数用途: 把一批文本编成子进程的输入；第一批带着正则本身。
    def request(self, texts: list[str]) -> bytes:
        rows = [text.encode("utf-8", "surrogatepass") for text in texts]
        head, self._head = self._head, b""
        return b"".join((head, struct.pack(f"!{len(rows) + 1}I", len(rows), *map(len, rows)), *rows))

    # 函数用途: 按序给出每条文本是否命中；进程中途结束时只给出已经算完的前几条。
    def search(self, texts: list[str]) -> list[bool]:
        rest = memoryview(self.request(texts))
        try:
            while rest:
                rest = rest[self.process.stdin.write(rest):]
        # absent: 子进程已按时限或取消结束，这一批一条也没有开始算，答案就是空的。
        except BrokenPipeError:
            return []
        answers = bytearray()
        while len(answers) < len(texts) and (part := self.process.stdout.read(65536)):
            answers += part
        return [answer == 0x31 for answer in answers]


# 从开头算起、除定长部分外至多一处次数不定的正则，或者不重复的一组这样的选择（最多十六个）：回退次数与文字长度成正比，可以就地判断。
#   本项目自己的参数格式都是这两种；插件接口一次调用会核对几百个值，不能为每个值起一个进程。
_ATOM = r"(?:[^\\\[\](){}*+?|.^$]|\\[^\w\s]|\\[dDsSwW]|\[\^?(?:[^\\\[\]]|\\.)+\]|\.)"
_FIXED = rf"(?:{_ATOM}(?:\{{\d{{1,3}}\}})?(?![*+?{{]))*+"
_ONE_RANGE = rf"{_FIXED}(?:{_ATOM}(?:[*+?]|\{{\d*,\d*\}}))?{_FIXED}"
_CHOICE = rf"{_FIXED}\((?:\?:)?{_ONE_RANGE}(?:\|{_ONE_RANGE}){{0,15}}\)\??{_FIXED}"
_JUDGED_IN_PLACE = re.compile(rf"\^(?:{_ONE_RANGE}|{_CHOICE})\$?")
# measured: 2026-12-22 在满载的 Mac 上，子进程判断一个值中位 41 毫秒，20 个同时跑最慢 298 毫秒；8 秒与 search_text 的时限相同，只有算不完的正则才会用满。
_JUDGE_SECONDS = 8.0


# LLM: 工具参数里的 pattern 由插件、MCP 服务或脚本的作者写，普通用户也能装自己的插件。^(\w+\s?)+$ 这样常见的写法遇到对不上的
#   60 个字符就永远算不完，不能让全部用户一起等。语法错误照旧抛 re.error。
# 函数用途: 判断一个值里能否找到外来的正则；到时限还没有算完时返回 None。
def finds_foreign_pattern(pattern: str, value: str) -> bool | None:
    if _JUDGED_IN_PLACE.fullmatch(pattern):
        return re.search(pattern, value) is not None
    judge = RegexProcess(re.compile(pattern))
    try:
        answer, _errors = judge.process.communicate(judge.request([value]), timeout=_JUDGE_SECONDS)
    except subprocess.TimeoutExpired:
        judge.process.kill()
        judge.process.communicate()
        return None
    return {b"1": True, b"0": False}.get(answer)


__all__ = ["RegexProcess", "finds_foreign_pattern"]
