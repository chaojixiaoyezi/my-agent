from __future__ import annotations

# LLM: S2-1（裁决 1）：每个封存段的删除都要有独立证明，`break` 只作"后面的段多半也还活着"的扫描优化。
#   按龄：段名日期（留一天余量）早于保留期；段尾仍在期内即保留，否则在字节预算内续扫整段、全部早于保留期才删
#   （Q-16），不依赖 SQL。
#   按量：轮转时的 manifest 记下的 DB 身份与当前库一致，且逐行读完整段、段内全部 event_id 都已不在表中。
#   读不出或损坏的段移入隔离目录并留记录，不阻塞其后的段；隔离段只按龄删除。活动文件从不打开、截断或替换。
#   合法事件行可以长于单拍字节预算：读不完的行把已读位置与解析状态记进绑定段身份的游标，下拍接着读，整行读完才裁决。
# 模块用途: 提供封存事件段的按龄判定、manifest 读取、按量续读证明与坏段隔离。
import codecs
import json
import math
import os
import re
import stat
import sys
import time
from contextlib import contextmanager
from datetime import date, timedelta
from functools import partial
from pathlib import Path

from ..common.json_io import _sync_parent_directory, write_private_json_file_atomic_unlocked
from ..common.nofollow_fs import ensure_private_dir, open_directory_beneath, unlink_file_beneath
from ..contracts.storage_lane_budget import (
    STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT,
    STORAGE_LANE_SLICE_BYTES,
    STORAGE_LANE_SLICE_ENTRIES,
)
from ..memory_archive._storage_dates import _coerce_datetime, _date_key
from .events import (
    EVENT_SEGMENT_MANIFEST_SCHEMA,
    _read_event_tail_line,
    event_maintenance_expired,
    event_segment_manifest_path,
)

_STAT_UNLINK_BY_DIR_FD = os.stat in os.supports_dir_fd and os.unlink in os.supports_dir_fd
_SCANDIR_BY_FD = os.scandir in os.supports_fd

# metadata 里按量证明续读游标的键；只记录当前正在核对的那一个段。
EVENT_SEGMENT_VERIFY_KEY = "events_segment_verify"
# 封存段目录下的隔离子目录名；坏段移进来后只按龄删除。
EVENT_SEGMENT_QUARANTINE_DIRNAME = "quarantine"
# manifest 与隔离记录都很小；超过此字节数按坏 manifest 处理，不读入内存。
EVENT_SEGMENT_MANIFEST_MAX_BYTES = 64 * 1024
# 段尾窗口字节数，与轮转判定封存日期时读取的尾窗一致。
EVENT_SEGMENT_TAIL_WINDOW_BYTES = 64 * 1024
# 按量证明的第一窗字节数；窗内全证完，下一窗才翻倍。
# measured: 真实事件行约 1 KB，64 KB 约六十行；原来一律读满 8 MB，本机一个人为此空转三千多圈。
EVENT_SEGMENT_FIRST_WINDOW_BYTES = 64 * 1024
# 一条 IN 查询的参数个数，兼容 SQLite 默认变量上限（与现有前缀删除批次一致）。
EVENT_SEGMENT_SQL_BATCH_COUNT = 900
# 轮转只产生 "<UTC 日期>[.<序号>].jsonl"；其他名字不是本维护封存的，不碰也不阻塞。
_SEGMENT_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})(?:\.\d+)?\.jsonl")


# 类用途: 段内容无法证明（坏行、缺换行）；调用方隔离该段。合法长行跨拍续读，不属于此类。
class EventSegmentCorrupt(ValueError):
    """段内容无法证明（坏行、缺换行）；调用方隔离该段。"""

    # 抛出前本拍已读的字节数，计入本拍预算。
    scanned_bytes = 0


# LLM: 普通（非协调者）本地事件维护在破坏性提交前复读策略被否决时抛出；携带结构化原因、可续游标与已提交计数。
# 类用途: 表示写门内策略复核拒绝继续执行本地事件删除。
class LocalEventsDeletionVetoed(RuntimeError):
    def __init__(self, reason: str, *, cursor: dict | None = None, progress: dict | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.cursor = cursor
        self.progress = progress


# 函数用途: 从轮转产生的段名取 UTC 日期；不是本维护封存的名字返回 None。
def segment_day(name: str) -> date | None:
    match = _SEGMENT_NAME.fullmatch(name)
    if match is None:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


# LLM: 段名是封段时尾行的 UTC 日期；并发写者的追加次序可能让段内出现晚一天的行，因此多留一天余量。
# 函数用途: 判断段名日期是否已整体落在保留期之外；没有保留期（策略不可读）时永远为否。
def segment_name_expired(day: date | None, age_before: float | None) -> bool:
    if day is None or age_before is None:
        return False
    return date.fromisoformat(_date_key(age_before)) - day > timedelta(days=1)


# LLM: 只读、no-follow、单链接普通文件；形状不符的对象不是本维护封存的段，抛 OSError 由调用方跳过且不改动它。
# 函数用途: 打开一个封存段并返回只读句柄与 fstat。
def open_segment(path: Path):
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    handle = os.fdopen(descriptor, "rb")
    try:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("event segment is not a single-link regular file")
    except BaseException:
        handle.close()
        raise
    return handle, info


# LLM: 优先只读 64KiB 尾窗；合法大事件行超过 64KiB 时在预算与片上限内续读找完整行起始，
#   本拍读窗内找不到行起点返回 (None, scanned)，由调用方转入可续的整段扫描逐行读完再裁决，绝不把大事件误判为坏段隔离。
# 函数用途: 返回段尾一行的 (event_id, created_at 秒) 与本次读取字节数。
def segment_tail_facts(path: Path, max_bytes: int) -> tuple[tuple[str, float] | None, int]:
    handle, info = open_segment(path)
    with handle:
        amount = min(info.st_size, EVENT_SEGMENT_TAIL_WINDOW_BYTES)
        if amount > max_bytes:
            return None, 0
        line, scanned, incomplete = _read_event_tail_line(
            handle, info.st_size, amount, min(max_bytes, STORAGE_LANE_SLICE_BYTES),
            EVENT_SEGMENT_TAIL_WINDOW_BYTES, require_terminal_newline=True,
        )
        if incomplete:
            error = EventSegmentCorrupt("incomplete event segment tail")
            error.scanned_bytes = scanned
            raise error
        if line is None:
            return None, scanned
    try:
        event_id, created_at = _line_facts(line)
        if created_at is None:
            raise EventSegmentCorrupt("event segment tail has no valid created_at")
    except EventSegmentCorrupt as error:
        # 坏尾也计入本次有界读取量，不把解析失败当作零成本。
        error.scanned_bytes = scanned
        raise
    return (event_id, created_at), scanned


# LLM: Q-16：段尾在窗口内就足以保留整段，尾已过期还要整段扫描。只对大于尾窗、且不在续扫中的段先读尾窗：
#   小段直接整段扫描只读一遍；续扫中的段上一拍已判过尾窗过期，不重读。尾行超出本拍读窗（或余量不够一个尾窗）时
#   不留原游标空转，同样转入整段续扫：下一拍起按续扫游标前进，尾窗只读这一次。
# 函数用途: 按龄判定前的段尾预检，返回 ("retained" | "scan", 已读字节)。
def segment_tail_precheck(
    path: Path, info: os.stat_result, max_bytes: int, age_before: float, *, resuming: bool,
) -> tuple[str, int]:
    if resuming or info.st_size <= EVENT_SEGMENT_TAIL_WINDOW_BYTES:
        return "scan", 0
    facts, scanned = segment_tail_facts(path, max_bytes)
    return ("retained" if facts is not None and facts[1] >= age_before else "scan"), scanned


def _line_facts(line: bytes) -> tuple[str, float | None]:
    try:
        record = json.loads(line)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise EventSegmentCorrupt("invalid event segment line") from error
    event_id = record.get("event_id") if isinstance(record, dict) else None
    if not isinstance(event_id, str) or not event_id:
        raise EventSegmentCorrupt("event segment line has no event_id")
    parsed = _coerce_datetime(record.get("created_at"))
    return event_id, parsed.timestamp() if parsed is not None else None


# 跨拍长行的逐块判定所用词法表：与 json.loads 同口径（严格控制字符、NaN/Infinity/-Infinity、ASCII 数字）。
_JSON_SPACE = re.compile(r"[ \t\n\r]*")
_JSON_STRING_BODY = re.compile(r'(?:[^"\\\x00-\x1f]++|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*+')
_JSON_DIGITS = re.compile(r"[0-9]*")
_JSON_ESCAPE_PREFIX = re.compile(r"\\(?:u[0-9a-fA-F]{0,3})?")
_JSON_DIGIT_CHARS = frozenset("0123456789")
_JSON_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_JSON_ESCAPE_CHARS = frozenset('"\\/bfnrt')
_JSON_LITERALS = {"t": "true", "f": "false", "n": "null", "N": "NaN", "I": "Infinity", "-": "-Infinity"}
# 只为裁决保留的两个顶层字段；其余内容只核语法，不留原文。
_LONG_LINE_FIELDS = ("event_id", "created_at")
# 解析位置：v 待值、a 数组首值或 ]、k 待键、o 对象首键或 }、: 待冒号、, 待逗号或收尾、e 顶层值已完、
#   s 值字符串内、K 键字符串内、n 数字内（子状态见 num）、l 字面量内（已读前缀见 pend）。
_LONG_LINE_MODES = frozenset("vako:,esKnl")
# 数字子状态：- 负号后、0 整数部为 0、i 整数位、. 小数点后、f 小数位、e 指数符后、E 指数符号后、x 指数位。
_NUMBER_STATES = frozenset("-0i.feEx")
_NUMBER_ENDS = frozenset("0ifx")
_NUMBER_RUNS = frozenset("ifx")
_NUMBER_INTS = frozenset("0i")
_NUMBER_WAITS = frozenset("-.eE")
_NUMBER_EXPONENTS = frozenset("0if")


# 函数用途: 构造与 _line_facts 同文的坏行诊断。
def _invalid_line() -> EventSegmentCorrupt:
    return EventSegmentCorrupt("invalid event segment line")


# 函数用途: 解析续读时截下的顶层字段原文；缺失或无法解析时按缺字段处理。
def _captured_value(raw: bytes | None):
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return None


# LLM: 一条长于单拍预算的事件行逐块喂入，块间状态可存进游标并在下拍（含进程重启后）原样恢复，整行读完才 finish 裁决。
#   判定与 _line_facts 的 json.loads 同口径：UTF-8 按 surrogatepass 增量解码，块内已完整的值交给标准库 C 扫描器
#   （同层成串的小元素/成员按读窗整批核验），跨块的外层结构由状态机接续；每个读窗至多一次整批、一次逐值 C 扫描落空，
#   最坏退回状态机，不重复扫描。
#   只留顶层 event_id/created_at 原文；嵌套深度与截取原文都以 manifest 上限为界，超出按坏行/缺字段处理，状态始终是小记录。
# 类用途: 跨拍续读并核验一条事件行的 JSON 结构，输出与 _line_facts 相同的 (event_id, created_at) 或坏行诊断。
class _LongLineScan:
    __slots__ = ("mode", "stack", "pend", "num", "digits", "field", "cap", "values", "top", "utf8")

    # 函数用途: 从行首开始的空状态：待顶层值、无未决字节。
    def __init__(self) -> None:
        self.mode, self.stack, self.pend, self.num, self.digits = "v", [], "", "", 0
        self.field, self.cap, self.values, self.top = "", None, {}, ""
        self.utf8 = codecs.getincrementaldecoder("utf-8")("surrogatepass")

    # 函数用途: 喂入本行接下来的一块字节（不含换行）；块内已能判定的语法错误立即抛出。
    def feed(self, data: bytes) -> None:
        try:
            text = (data.decode("ascii") if data.isascii() and not self.utf8.getstate()[0]
                    else self.utf8.decode(data))
        except UnicodeDecodeError as error:
            raise _invalid_line() from error
        index, size = 0, len(text)
        window_end, window, base, fast, batch, scan_once = 0, "", 0, False, False, None
        while index < size:
            mode = self.mode
            if mode == "s" or mode == "K":
                index = self._string(text, index, size)
                continue
            if mode == "n":
                index = self._number(text, index, size)
                continue
            if mode == "l":
                index = self._literal(text, index, size)
                continue
            index = _JSON_SPACE.match(text, index).end()
            if index == size:
                break
            char = text[index]
            stack = self.stack
            element = (mode == "v" or mode == "a" and char != "]") and stack and not self.field
            member = (mode == "k" or mode == "o" and char != "}") and len(stack) > 1
            if element or member:
                if index >= window_end:
                    window_end = min(size, index + EVENT_SEGMENT_TAIL_WINDOW_BYTES)
                    window, base, fast, batch = text[index:window_end], index, True, True
                # 同层成串的标量元素或嵌套对象成员（顶层对象的成员要截取字段，不在此列）：以读窗内最后一个逗号为界整批
                #   交给 json.loads，解析成功即证明这一段是该容器内完整的逗号分隔序列；每窗至多试一次，失败退回逐值处理。
                if batch and (member or stack[-1] == "[" and char != "{" and char != "["):
                    batch = False
                    comma = window.rfind(",", index - base)
                    if comma > index - base:
                        try:
                            json.loads(stack[-1] + window[index - base:comma] + ("]" if stack[-1] == "[" else "}"))
                        except (ValueError, RecursionError):
                            pass
                        else:
                            index = base + comma
                            self.mode = ","
                            continue
                if fast and element:
                    scan_once = scan_once or json.JSONDecoder().scan_once
                    try:
                        end = scan_once(window, index - base)[1]
                    except (StopIteration, ValueError, RecursionError):
                        end = len(window)
                    # 数字的终点要再看两个字符（小数点、指数）；离读窗末尾不足两个字符时交给状态机。
                    if end + 2 < len(window):
                        index = base + end
                        self._value_done()
                        continue
                    fast = False
            self._structure(char)
            index += 1
        if len(self.stack) > EVENT_SEGMENT_MANIFEST_MAX_BYTES:
            raise _invalid_line()

    # 函数用途: 整行喂完后裁决，返回 (event_id, created_at 秒)；与 _line_facts 抛同样的诊断。
    def finish(self) -> tuple[str, float | None]:
        try:
            self.utf8.decode(b"", True)
        except UnicodeDecodeError as error:
            raise _invalid_line() from error
        if self.mode == "n":
            if self.num not in _NUMBER_ENDS:
                raise _invalid_line()
            self._number_done()
        if self.mode != "e":
            raise _invalid_line()
        event_id = _captured_value(self.values.get("event_id")) if self.top == "{" else None
        if not isinstance(event_id, str) or not event_id:
            raise EventSegmentCorrupt("event segment line has no event_id")
        parsed = _coerce_datetime(_captured_value(self.values.get("created_at")))
        return event_id, parsed.timestamp() if parsed is not None else None

    # 函数用途: 导出可 JSON 持久化的续读状态；原文按 latin-1 承载 UTF-8 字节，写入不受孤立代理字符影响。
    def state(self) -> dict:
        return {"mode": self.mode, "stack": "".join(self.stack), "pend": self.pend, "num": self.num,
                "digits": self.digits, "field": self.field,
                "cap": None if self.cap is None else self.cap.decode("latin-1"),
                "values": {key: value.decode("latin-1") for key, value in self.values.items()},
                "top": self.top, "utf8": self.utf8.getstate()[0].decode("latin-1")}

    # LLM: 游标来自本库 metadata 或 owner 维护回执；类型、取值与结构互相不符时返回 None，调用方从行首重读，绝不带坏状态续读。
    # 函数用途: 从持久化状态恢复续读器。
    @classmethod
    def restore(cls, state: object) -> _LongLineScan | None:
        if type(state) is not dict:
            return None
        scan = cls()
        try:
            mode, stack, pend, num, digits = (state[key] for key in ("mode", "stack", "pend", "num", "digits"))
            field, cap, values, top, utf8 = (state[key] for key in ("field", "cap", "values", "top", "utf8"))
            if (type(mode) is not str or mode not in _LONG_LINE_MODES or type(stack) is not str
                    or len(stack) > EVENT_SEGMENT_MANIFEST_MAX_BYTES or stack.strip("{[") or type(pend) is not str
                    or type(num) is not str or type(digits) is not int or digits < 0
                    or field not in ("", *_LONG_LINE_FIELDS) or type(top) is not str or len(top) > 1
                    or type(values) is not dict or type(utf8) is not str or len(utf8) > 3
                    or (cap is not None and (type(cap) is not str or len(cap) > EVENT_SEGMENT_MANIFEST_MAX_BYTES))):
                return None
            if (num not in _NUMBER_STATES) if mode == "n" else num or mode == "e" and stack:
                return None
            if (mode in "ko:K," and not stack or mode in "ko:K" and stack[-1] != "{"
                    or mode == "a" and stack[-1:] != "["):
                return None
            if mode == "l":
                target = _JSON_LITERALS.get(pend[:1])
                if target is None or not 0 < len(pend) < len(target) or not target.startswith(pend):
                    return None
            elif pend and (mode not in "sK" or _JSON_ESCAPE_PREFIX.fullmatch(pend) is None):
                return None
            for key, value in values.items():
                if key not in _LONG_LINE_FIELDS or type(value) is not str or len(value) > EVENT_SEGMENT_MANIFEST_MAX_BYTES:
                    return None
                scan.values[key] = value.encode("latin-1")
            if scan.utf8.decode(utf8.encode("latin-1")):
                return None
            scan.mode, scan.stack, scan.pend, scan.num, scan.digits = mode, list(stack), pend, num, digits
            scan.field, scan.top = field, top
            scan.cap = None if cap is None else bytearray(cap.encode("latin-1"))
        except (KeyError, UnicodeError):
            return None
        return scan

    # 函数用途: 处理一个结构字符（值起始、括号、冒号、逗号），不合语法即抛坏行。
    def _structure(self, char: str) -> None:
        mode = self.mode
        if mode == "v" or mode == "a":
            if char == "]" and mode == "a":
                self._close()
            else:
                self._value(char)
        elif (mode == "k" or mode == "o") and char == '"':
            self.mode = "K"
            self.cap = bytearray(b'"') if self.stack == ["{"] else None
        elif mode == "o" and char == "}":
            self._close()
        elif mode == ":" and char == ":":
            self.mode = "v"
        elif mode == "," and char == ",":
            self.mode = "k" if self.stack[-1] == "{" else "v"
        elif mode == "," and char == ("}" if self.stack[-1] == "{" else "]"):
            self._close()
        else:
            raise _invalid_line()

    # 函数用途: 按首字符进入一个值；顶层对象的 event_id/created_at 值开始截取原文。
    def _value(self, char: str) -> None:
        if char == "{" or char == "[":
            mode = "o" if char == "{" else "a"
        elif char == '"':
            mode = "s"
        elif char == "-" or char in _JSON_DIGIT_CHARS:
            mode, self.num = "n", "-" if char == "-" else "0" if char == "0" else "i"
            self.digits = 0 if char == "-" else 1
        elif char in _JSON_LITERALS:
            mode, self.pend = "l", char
        else:
            raise _invalid_line()
        member = self.field if self.stack == ["{"] else ""
        if not self.stack:
            self.top = char
        if mode == "o" or mode == "a":
            if member:
                # 顶层字段的值是对象或数组：与 json.loads 后取字段一样视作不可用（null）。
                self.values[member], self.field = b"null", ""
            self.stack.append(char)
        elif member:
            self.cap = bytearray(char.encode("ascii"))
        self.mode = mode

    # 函数用途: 一个值结束：落下截取的字段原文（超界记为 null），回到逗号或顶层结束状态。
    def _value_done(self) -> None:
        if self.field:
            self.values[self.field] = b"null" if self.cap is None else bytes(self.cap)
            self.field = ""
        self.cap = None
        self.mode = "," if self.stack else "e"

    # 函数用途: 关闭当前对象或数组。
    def _close(self) -> None:
        self.stack.pop()
        self._value_done()

    # 函数用途: 追加截取原文（UTF-8 字节）；超过上限即放弃截取。
    def _capture(self, text: str, start: int, end: int) -> None:
        if self.cap is not None:
            piece = (text[start:end].encode("utf-8", "surrogatepass")
                     if end - start <= EVENT_SEGMENT_MANIFEST_MAX_BYTES else None)
            if piece is None or len(self.cap) + len(piece) > EVENT_SEGMENT_MANIFEST_MAX_BYTES:
                self.cap = None
            else:
                self.cap += piece

    # 函数用途: 续读字符串体到引号、转义或块尾，返回新位置；键名结束时判定是否为关注字段。
    def _string(self, text: str, index: int, size: int) -> int:
        if self.pend:
            index = self._escape(text, index, size)
            if self.pend:
                return index
        end = _JSON_STRING_BODY.match(text, index).end()
        self._capture(text, index, end)
        if end == size:
            return end
        char = text[end]
        if char == '"':
            self._capture(text, end, end + 1)
            if self.mode == "s":
                self._value_done()
                return end + 1
            name = _captured_value(None if self.cap is None else bytes(self.cap))
            self.field = name if name in _LONG_LINE_FIELDS else ""
            self.cap = None
            self.mode = ":"
            return end + 1
        if char != "\\":
            raise _invalid_line()
        self._capture(text, end, end + 1)
        self.pend = "\\"
        return self._escape(text, end + 1, size)

    # 函数用途: 续读跨块的转义序列（\x 或 \uXXXX）。
    def _escape(self, text: str, index: int, size: int) -> int:
        pend = self.pend
        while pend and index < size:
            char = text[index]
            if len(pend) == 1 and char == "u":
                pend = "\\u"
            elif len(pend) == 1 and char in _JSON_ESCAPE_CHARS or len(pend) == 5 and char in _JSON_HEX_CHARS:
                pend = ""
            elif len(pend) > 1 and char in _JSON_HEX_CHARS:
                pend += char
            else:
                raise _invalid_line()
            self._capture(text, index, index + 1)
            index += 1
        self.pend = pend
        return index

    # 函数用途: 按 JSON 数字文法续读数字（含 -Infinity 分支），遇到非数字字符时结束该值。
    def _number(self, text: str, index: int, size: int) -> int:
        while index < size:
            state = self.num
            if state in _NUMBER_RUNS:
                end = _JSON_DIGITS.match(text, index).end()
                self._capture(text, index, end)
                if state == "i":
                    self.digits += end - index
                index = end
                if index == size:
                    return index
            char = text[index]
            if char in _JSON_DIGIT_CHARS and state in _NUMBER_WAITS:
                following = "f" if state == "." else "x" if state == "e" or state == "E" else "0" if char == "0" else "i"
                self.digits = 1 if state == "-" else self.digits
            elif char == "." and state in _NUMBER_INTS:
                following = "."
            elif (char == "e" or char == "E") and state in _NUMBER_EXPONENTS:
                following = "e"
            elif (char == "+" or char == "-") and state == "e":
                following = "E"
            elif char == "I" and state == "-":
                self._capture(text, index, index + 1)
                self.mode, self.num, self.pend = "l", "", "-I"
                return index + 1
            elif state in _NUMBER_ENDS:
                self._number_done()
                return index
            else:
                raise _invalid_line()
            self._capture(text, index, index + 1)
            self.num = following
            index += 1
        return index

    # 函数用途: 数字结束；整数位数超过解释器上限按坏行处理。
    def _number_done(self) -> None:
        # 与 json.loads 一样受解释器整数位数上限约束（小数、指数形式不受限）。
        limit = sys.get_int_max_str_digits()
        if self.num in _NUMBER_INTS and limit and self.digits > limit:
            raise _invalid_line()
        self.num = ""
        self._value_done()

    # 函数用途: 续读 true/false/null/NaN/Infinity/-Infinity 字面量。
    def _literal(self, text: str, index: int, size: int) -> int:
        pend = self.pend
        target = _JSON_LITERALS[pend[0]]
        take = text[index:index + len(target) - len(pend)]
        if not target.startswith(take, len(pend)):
            raise _invalid_line()
        self._capture(text, index, index + len(take))
        pend += take
        if len(pend) == len(target):
            self.pend = ""
            self._value_done()
        else:
            self.pend = pend
        return index + len(take)


# LLM: 续读状态只对游标当前位置起头的那一行有效：in-progress 记 (start, read, scan)；按量证明里已读完仍在表中的长行
#   另记 (start, end, event_id)，下拍只查表不重读。位置、类型或解析状态不符一律丢弃，调用方从行首重读。
# 函数用途: 取回与游标位置相符的长行续读记录；没有或不可信时返回 None。
def _cursor_line(cursor: dict, offset: int, size: int, *, allow_live: bool) -> dict | None:
    line = cursor.get("line")
    if type(line) is not dict or type(line.get("start")) is not int or line["start"] != offset:
        return None
    if "event_id" in line:
        end, event_id = line.get("end"), line.get("event_id")
        if allow_live and type(end) is int and offset < end <= size and type(event_id) is str and event_id:
            return {"start": offset, "end": end, "event_id": event_id}
        return None
    read = line.get("read")
    if type(read) is not int or not offset < read < size or _LongLineScan.restore(line.get("scan")) is None:
        return None
    return {"start": offset, "read": read, "scan": line["scan"]}


# LLM: manifest 缺失、过大、坏 JSON、版本或字段不符都返回 None：该段只走按龄规则（更保守），不视为坏段。
# 函数用途: 读取并校验封存段旁的 manifest。
def read_segment_manifest(segment: Path) -> dict | None:
    try:
        descriptor = os.open(event_segment_manifest_path(segment),
                             os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > EVENT_SEGMENT_MANIFEST_MAX_BYTES:
                return None
            manifest = json.loads(handle.read(EVENT_SEGMENT_MANIFEST_MAX_BYTES + 1))
    except (OSError, ValueError, UnicodeError, RecursionError):
        return None
    if not isinstance(manifest, dict) or manifest.get("schema") != EVENT_SEGMENT_MANIFEST_SCHEMA:
        return None
    if manifest.get("boundary_proven") is False:
        return None
    if manifest.get("segment") != segment.name:
        return None
    for key in ("db_identity", "first_event_id", "last_event_id"):
        if not isinstance(manifest.get(key), str) or not manifest[key] or re.search(r"[\ud800-\udfff]", manifest[key]):
            return None
    for key in ("bytes", "mtime_ns"):
        if type(manifest.get(key)) is not int or manifest[key] < 0:
            return None
    return manifest


# LLM: 只认单链接普通文件；返回 (lstat 结果, (dev, ino, size, mtime_ns)) 供提交前比对。
# 函数用途: 取得封存段的非跟随文件身份，拒绝符号链接、目录和硬链接。
def segment_file_identity(path: Path) -> tuple[os.stat_result, tuple[int, int, int, int]]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("event segment is not a single-link regular file")
    return info, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


# LLM: 游标绑定 (segment, dev, ino, bytes, mtime_ns)；任一项变化都重置为 0，绝不跨文件版本沿用已扫前缀。
#   读到一半的长行另记 line（行起点须等于 offset），随同一文件身份一起恢复或一起丢弃。
# 函数用途: 校验并恢复封存段的按龄续扫位置。
def age_scan_cursor(cursor: object, segment: Path, info: os.stat_result) -> dict:
    fresh = {
        "kind": "age_max",
        "segment": segment.name,
        "dev": info.st_dev,
        "ino": info.st_ino,
        "bytes": info.st_size,
        "mtime_ns": info.st_mtime_ns,
        "offset": 0,
        "lines": 0,
        "max_created_at": None,
    }
    if not isinstance(cursor, dict) or any(
        cursor.get(key) != fresh[key] for key in ("kind", "segment", "dev", "ino", "bytes", "mtime_ns")
    ):
        return fresh
    offset, lines = cursor.get("offset"), cursor.get("lines")
    if type(offset) is not int or type(lines) is not int or not 0 <= offset <= info.st_size or lines < 0:
        return fresh
    max_created_at = cursor.get("max_created_at")
    line = _cursor_line(cursor, offset, info.st_size, allow_live=False)
    if offset == 0:
        return fresh if line is None else {**fresh, "line": line}
    if lines <= 0 or type(max_created_at) not in (int, float) or not math.isfinite(max_created_at):
        return fresh
    resumed = {**fresh, "offset": offset, "lines": lines, "max_created_at": float(max_created_at)}
    if line is not None:
        resumed["line"] = line
    return resumed


# 函数用途: 把一行的 created_at 并入按龄扫描的最大值，返回 (新最大值, 该行是否仍在保留窗口内)；缺时间视为坏段。
def _age_line_fact(created_at: float | None, max_ts: float | None, age_before: float | None) -> tuple[float, bool]:
    if created_at is None or not math.isfinite(created_at):
        raise EventSegmentCorrupt("event segment line has no valid created_at")
    return (created_at if max_ts is None or created_at > max_ts else max_ts,
            age_before is not None and created_at >= age_before)


# LLM: Q-16：在现有字节预算内按 64KiB 块流式续扫整段，求真实 max_created_at；遇到窗口内记录立即返回 retained，
#   预算耗尽返回 partial 并保留续点，绝不回退到尾行删除。扫描前后核对同一文件身份 (dev, ino, size, mtime_ns)。
#   调用方先读段尾：段尾仍在窗口内直接保留，只有段尾已过期的段才走这里。
#   R2-03/R2-04：本拍从行首读起仍读不完的行交给 _LongLineScan，已读位置与解析状态记进游标 line，下拍接着读，
#   整行读完才取 created_at 裁决；本拍读过完整行后剩下的半行照旧丢弃，下拍它位于行首、可用整拍预算，每字节至多读两遍。
# 函数用途: 对段尾已过期的封存段执行有界可续扫描，返回 (状态, 游标, 已读字节, 文件身份)。
def scan_segment_max_created_at(
    segment: Path, cursor: object, max_bytes: int, *, age_before: float | None = None,
) -> tuple[str, dict, int, tuple[int, int, int, int] | None]:
    handle, info = open_segment(segment)
    file_id = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    scanned = 0
    retained = False
    with handle:
        if info.st_size == 0:
            error = EventSegmentCorrupt("empty event segment")
            error.scanned_bytes = 0
            raise error
        position = age_scan_cursor(cursor, segment, info)
        line = position.pop("line", None)
        long_line = None if line is None else _LongLineScan.restore(line["scan"])
        initial_offset = position["offset"]
        read_pos = initial_offset if line is None else line["read"]
        handle.seek(read_pos)
        # 半行按块暂存，找到换行时一次拼接，长行不做逐块重拼。
        carry: list[bytes] = []
        max_ts = position["max_created_at"]
        try:
            while not retained and scanned < max_bytes and read_pos < info.st_size:
                amount = min(EVENT_SEGMENT_TAIL_WINDOW_BYTES, max_bytes - scanned, info.st_size - read_pos)
                chunk = handle.read(amount)
                if not chunk:
                    break
                scanned += len(chunk)
                read_pos += len(chunk)
                if long_line is not None:
                    end = chunk.find(b"\n")
                    long_line.feed(chunk if end < 0 else chunk[:end])
                    if end < 0:
                        continue
                    max_ts, retained = _age_line_fact(long_line.finish()[1], max_ts, age_before)
                    long_line = None
                    position.update(offset=read_pos - len(chunk) + end + 1, lines=position["lines"] + 1,
                                    max_created_at=max_ts)
                    chunk = chunk[end + 1:]
                    if retained:
                        break
                cut = chunk.rfind(b"\n") + 1
                if cut == 0:
                    if chunk:
                        carry.append(chunk)
                    continue
                buf = b"".join((*carry, chunk))
                cut += len(buf) - len(chunk)
                start = 0
                parsed_lines = 0
                while start < cut:
                    end = buf.index(b"\n", start)
                    max_ts, retained = _age_line_fact(_line_facts(buf[start:end])[1], max_ts, age_before)
                    parsed_lines += 1
                    if retained:
                        break
                    start = end + 1
                position["offset"] += cut
                position["lines"] += parsed_lines
                position["max_created_at"] = max_ts
                carry = [buf[cut:]] if cut < len(buf) else []
            if (not retained and long_line is None and carry and position["offset"] == initial_offset
                    and read_pos < info.st_size):
                long_line = _LongLineScan()
                for piece in carry:
                    long_line.feed(piece)
                carry = []
        except EventSegmentCorrupt as error:
            error.scanned_bytes = scanned
            raise
        after = os.fstat(handle.fileno())
        if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != file_id:
            return "changed", {}, scanned, None
    if retained:
        return "retained", {}, scanned, file_id
    if read_pos >= info.st_size:
        if carry or long_line is not None:
            error = EventSegmentCorrupt("event segment does not end with a newline")
            error.scanned_bytes = scanned
            raise error
        if position["lines"] == 0 or position["max_created_at"] is None:
            error = EventSegmentCorrupt("empty event segment")
            error.scanned_bytes = scanned
            raise error
        if age_before is not None and position["max_created_at"] < age_before:
            return "expired", position, scanned, file_id
        return "retained", {}, scanned, file_id
    if long_line is not None:
        position["line"] = {"start": position["offset"], "read": read_pos, "scan": long_line.state()}
    return "partial", position, scanned, file_id


# LLM: 游标只对同名段、同一 DB 身份、同 inode/大小/mtime 有效；任何一项变了都从头读（已证明的前缀不跨文件身份继承）。
#   读到一半或已读完仍在表中的长行另记 line（行起点须等于 offset），与同一文件身份一起恢复或一起丢弃。
# 函数用途: 取得本段可续读的位置，没有可用游标时返回从 0 开始的新游标。
def segment_cursor(cursor: object, segment: Path, info: os.stat_result, identity: str) -> dict:
    fresh = {"segment": segment.name, "identity": identity, "ino": info.st_ino, "bytes": info.st_size,
             "mtime_ns": info.st_mtime_ns, "offset": 0, "lines": 0, "first_event_id": "", "last_event_id": ""}
    if not isinstance(cursor, dict) or any(cursor.get(key) != fresh[key] for key in
                                           ("segment", "identity", "ino", "bytes", "mtime_ns")):
        return fresh
    offset, lines = cursor.get("offset"), cursor.get("lines")
    if type(offset) is not int or type(lines) is not int or not 0 <= offset <= info.st_size or lines < 0:
        return fresh
    first, last = cursor.get("first_event_id"), cursor.get("last_event_id")
    if not isinstance(first, str) or not isinstance(last, str) or (offset and not (first and last)):
        return fresh
    resumed = {**fresh, "offset": offset, "lines": lines, "first_event_id": first, "last_event_id": last}
    line = _cursor_line(cursor, offset, info.st_size, allow_live=True)
    if line is not None:
        resumed["line"] = line
    if isinstance(cursor.get("tail"), str):
        resumed["tail"] = cursor["tail"]
    return resumed


# LLM: 事件按先后封存、也按先后删除，还没证明的第一行通常就定了结论。先看一小窗，窗内全证完才看翻倍的下一窗；
#   一上来就读满整拍预算，结论照样是“第一行还在用”，却把本拍读完，排在后面的收尾永远轮不到，本人的维护停不下来。
# 函数用途: 在本拍的字节预算与期限内续证一个封存段，返回 (状态, 游标, 读取字节数)；状态见 _verify_segment_window。
def verify_segment_absent(conn, segment: Path, manifest: dict, identity: str, cursor: object,
                          max_bytes: int) -> tuple[str, dict, int]:
    window, scanned = EVENT_SEGMENT_FIRST_WINDOW_BYTES, 0
    while True:
        try:
            state, cursor, read = _verify_segment_window(
                conn, segment, manifest, identity, cursor, min(window, max_bytes - scanned))
        except EventSegmentCorrupt as error:
            error.scanned_bytes += scanned
            raise
        scanned += read
        if state != "partial" or scanned >= max_bytes or event_maintenance_expired():
            return state, cursor, scanned
        window *= 2


# LLM: 只执行 SELECT；表里仍有的 ID 才算活。同一 DB 身份下行一旦删除不会再出现，所以已证明的前缀可以跨拍保留。
#   R2-03/R2-04：本拍从行首读起仍读不完的行交给 _LongLineScan 续读（游标 line 记已读位置与解析状态），整行读完才
#   取 event_id 查表；读完仍在表中的长行记下 (start, end, event_id)，之后每拍只查表不重读。
# 函数用途: 逐行读一窗 [offset, 窗口) 的完整行并查表，返回 (状态, 游标, 读取字节数)。
#   状态：absent（整段证毕）、live（遇到仍在表中的 ID）、partial（预算用尽）、mismatch（文件已不是 manifest 描述的那份）。
def _verify_segment_window(conn, segment: Path, manifest: dict, identity: str, cursor: object,
                           max_bytes: int) -> tuple[str, dict, int]:
    handle, info = open_segment(segment)
    with handle:
        if info.st_size != manifest["bytes"] or info.st_mtime_ns != manifest["mtime_ns"]:
            return "mismatch", {}, 0
        position = segment_cursor(cursor, segment, info, identity)
        line = position.pop("line", None)
        offset = position["offset"]
        # 清单只是提示。预算内从同一描述符核实末行，长行留给原有的逐窗验证。同一份文件核过一次就记在游标里，不每拍重读。
        tail_bytes = 0
        if not offset and line is None and _first_live_row(conn, [manifest["last_event_id"]]) is not None:
            if position.get("tail") == manifest["last_event_id"]:
                return "live", position, 0
            tail_bytes = min(info.st_size, max_bytes // 2)
            handle.seek(info.st_size - tail_bytes)
            tail = handle.read(tail_bytes)
            if tail.endswith(b"\n") and (tail_bytes == info.st_size or b"\n" in tail[:-1]):
                last = position["tail"] = _line_facts(tail[:-1].rsplit(b"\n", 1)[-1])[0]
                return ("live" if last == manifest["last_event_id"] else "mismatch"), position, tail_bytes
        rows = []
        if line is not None and "event_id" in line:
            if _first_live_row(conn, [line["event_id"]]) is not None:
                return "live", {**position, "line": line}, 0
            rows.append((line["event_id"], line["end"] - offset))
        long_line = None if line is None or "scan" not in line else _LongLineScan.restore(line["scan"])
        read_from = line["end"] if rows else offset if long_line is None else line["read"]
        amount = min(max_bytes - tail_bytes, info.st_size - read_from)
        handle.seek(read_from)
        data = handle.read(amount) if amount > 0 else b""
    scanned = len(data) + tail_bytes
    at_end = read_from + len(data) >= info.st_size
    finished_long = False
    try:
        start = 0
        if long_line is not None:
            end = data.find(b"\n")
            long_line.feed(data if end < 0 else data[:end])
            if end < 0:
                if at_end:
                    raise EventSegmentCorrupt("event segment does not end with a newline")
                position["line"] = {"start": offset, "read": read_from + len(data), "scan": long_line.state()}
                return "partial", position, scanned
            rows.append((long_line.finish()[0], read_from + end + 1 - offset))
            finished_long = True
            start = end + 1
        if not at_end:
            cut = data.rfind(b"\n") + 1
            if cut == 0 and not rows:
                long_line = _LongLineScan()
                long_line.feed(data)
                position["line"] = {"start": offset, "read": read_from + len(data), "scan": long_line.state()}
                return "partial", position, scanned
            data = data[:max(cut, start)]
        elif len(data) > start and not data.endswith(b"\n"):
            raise EventSegmentCorrupt("event segment does not end with a newline")
        while start < len(data):
            end = data.index(b"\n", start)
            rows.append((_line_facts(data[start:end])[0], end + 1 - start))
            start = end + 1
    except EventSegmentCorrupt as error:
        error.scanned_bytes = scanned
        raise
    checked = int(line is not None and "event_id" in line)
    live_at = _first_live_row(conn, [event_id for event_id, _size in rows[checked:]])
    if live_at is not None:
        live_at += checked
    proven = rows if live_at is None else rows[:live_at]
    if proven:
        if position["offset"] == 0:
            position["first_event_id"] = proven[0][0]
        position.update(offset=position["offset"] + sum(size for _event_id, size in proven),
                        lines=position["lines"] + len(proven), last_event_id=proven[-1][0])
    if live_at is not None:
        if live_at == 0 and finished_long:
            position["line"] = {"start": offset, "end": offset + rows[0][1], "event_id": rows[0][0]}
        return "live", position, scanned
    if position["offset"] < info.st_size:
        return "partial", position, scanned
    if (position["first_event_id"], position["last_event_id"]) != (manifest["first_event_id"],
                                                                   manifest["last_event_id"]):
        return "mismatch", {}, scanned
    return "absent", position, scanned


# LLM: 每查一个 ID 都是大表里的一次随机读。第一行还在用时只查它一个；前面都没了才逐批翻倍，直到一条查询的上限。
# 函数用途: 返回第一个仍在表中的 ID 的位置，全都不在时返回 None。
def _first_live_row(conn, identifiers: list[str]) -> int | None:
    offset, count = 0, 1
    while offset < len(identifiers):
        batch = identifiers[offset:offset + count]
        placeholders = ",".join("?" for _ in batch)
        present = {row[0] for row in conn.execute(
            f"SELECT event_id FROM events WHERE event_id IN ({placeholders})", batch)}
        if present:
            return offset + next(index for index, event_id in enumerate(batch) if event_id in present)
        offset += len(batch)
        count = min(count * 2, EVENT_SEGMENT_SQL_BATCH_COUNT)
    return None


# LLM: 同文件系统内 rename，不复制、不改内容；manifest 随段一起移动；记录只含段名、原因和时间，不含事件正文。
#   名字冲突按轮转同样的有界序号探测，探测用尽则原地保留并上抛，由调用方记错误。
# 函数用途: 把坏段移入隔离目录并写一份隔离记录，返回隔离后的路径。
def quarantine_segment(segment: Path, reason: str, write) -> Path:
    directory = segment.parent / EVENT_SEGMENT_QUARANTINE_DIRNAME
    write(partial(ensure_private_dir, directory))
    stem = segment.name.removesuffix(".jsonl")
    for number in range(STORAGE_LANE_SLICE_ENTRIES + 1):
        target = directory / (f"{stem}.q{number}.jsonl" if number else segment.name)
        if not os.path.lexists(target):
            break
    else:
        raise FileExistsError(f"event segment quarantine names exhausted: {segment.name}")
    manifest = event_segment_manifest_path(segment)
    size = os.stat(segment, follow_symlinks=False).st_size
    write(partial(os.rename, segment, target))
    if os.path.lexists(manifest):
        write(partial(os.rename, manifest, event_segment_manifest_path(target)))
    write(partial(write_private_json_file_atomic_unlocked, _quarantine_record_path(target), {
        "segment": segment.name, "reason": reason, "bytes": size, "quarantined_at": time.time()}))
    write(partial(_sync_parent_directory, segment))
    return target


def _quarantine_record_path(segment: Path) -> Path:
    return segment.with_name(segment.name.removesuffix(".jsonl") + ".quarantine.json")


# 函数用途: 区分实际封存目录、缺失目录与不能访问的链接。
def _event_directory_identity(directory: Path) -> tuple[int, int] | None:
    try:
        info = directory.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return (info.st_dev, info.st_ino) if stat.S_ISDIR(info.st_mode) else None


# LLM: 支持目录描述符的平台固定已验证目录；移植路径复核同一目录身份。
# 函数用途: 惰性枚举真实封存目录，退出时关闭扫描器与目录描述符。
@contextmanager
def _event_directory_entries(directory: Path):
    identity = _event_directory_identity(directory)
    if identity is None:
        yield ()
    elif _SCANDIR_BY_FD:
        descriptor = open_directory_beneath(directory, ())
        try:
            with os.scandir(descriptor) as entries:
                yield entries
        finally:
            os.close(descriptor)
    else:
        with os.scandir(directory) as entries:
            if _event_directory_identity(directory) != identity:
                raise OSError("event directory changed during discovery")
            yield entries


# 函数用途: 判断目录项是不是普通的封存 JSONL 文件。
def _is_segment_entry(entry) -> bool:
    return entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False)


# LLM: 按需检查两处目录，找到第一条实体文件就停止，不读取段正文。
# 函数用途: 发现仅剩常规或隔离封存段的旧工作区。
def events_daily_has_segments(segment_dir: Path) -> bool:
    if _event_directory_identity(segment_dir) is None:
        return False
    for directory in (segment_dir, segment_dir / EVENT_SEGMENT_QUARANTINE_DIRNAME):
        with _event_directory_entries(directory) as entries:
            if any(_is_segment_entry(entry) for entry in entries):
                return True
    return False


# 函数用途: 记录可定位的单段错误，沿用通道回执条数上限。
def _record_legacy_segment_error(result: dict, code: str, name: str, error: Exception) -> None:
    if len(result["errors"]) < STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT:
        result["errors"].append({"code": code, "path": name, "error_type": type(error).__name__})


# 函数用途: 从已有 stat 结果生成固定文件身份元组，排除只读访问造成的 atime 变化。
def event_segment_snapshot_stamp(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


# 函数用途: 固定尾窗读取所使用的文件身份，排除只读访问造成的 atime 变化。
def _legacy_segment_stamp(path: Path) -> tuple[int, ...]:
    return event_segment_snapshot_stamp(path.lstat())


# LLM: Q-22：按持久化游标轮转候选顺序；先续扫未完成段，再推进 after 之后的新段，最后重验未解决失败项。
# 函数用途: 根据上一轮持久化游标计算本轮无库封存段的有序扫描列表。
def _legacy_scan_candidates(
    names: list[str], after: str, incoming_scan: dict | None, incoming_retry: list[str],
) -> tuple[list[str], str]:
    names_set = set(names)
    retry = [name for name in incoming_retry if name in names_set]
    scan_name = incoming_scan.get("segment") if isinstance(incoming_scan, dict) else None
    if isinstance(scan_name, str) and scan_name in names_set:
        start_index = names.index(scan_name)
        tail = names[start_index:]
        tail_set = set(tail)
        return tail + [name for name in retry if name not in tail_set], (names[start_index - 1] if start_index else "")
    if after:
        tail = [name for name in names if name > after]
        if tail:
            tail_set = set(tail)
            return tail + [name for name in retry if name not in tail_set], after
    return names, ""


# LLM: 仅组装下轮可续游标；预算耗尽保留 after 与段内偏移，未解决失败保留 retry_segments 与重验位置。
# 函数用途: 根据本轮扫描进度与未解决项构造可持久化的无库事件游标。
def _build_legacy_next_cursor(
    *, budget_exhausted: bool, last_done: str, next_scan: dict | None,
    unresolved: list[str], unvisited_retry: list[str], complete: bool,
) -> dict:
    combined_retry = list(dict.fromkeys([*unresolved, *unvisited_retry]))[:STORAGE_LANE_SLICE_ENTRIES]
    if budget_exhausted:
        cursor: dict = {"after": last_done}
        if next_scan is not None:
            cursor["segment_scan"] = next_scan
        if combined_retry:
            cursor["retry_segments"] = combined_retry
            cursor["resume_at"] = combined_retry[0]
        return cursor
    if combined_retry:
        return {"after": "", "retry_segments": combined_retry, "resume_at": combined_retry[0]}
    if not complete:
        return {"after": ""}
    return {}


# LLM: Q-16/Q-17/Q-22/Q-23：不推断 SQL 事实；段尾仍在窗口内即保留，段尾已过期的段在字节预算内
#   流式续扫求整段最大值，预算不足留给下轮、绝不按尾行放行。T8-05/Q-23：删除到期段或到期隔离段失败时 ok 为假，
#   读不出或隔离失败沿有库分支口径保持 ok=True，但必须置 complete=False、单独计入 failed_segments 并保留重验位置；
#   成功隔离的坏段只计 quarantined_segments，不与本轮操作失败混计。
# 函数用途: 在原写门里独立清理无库工作区的过期段及已有隔离段，并返回可续游标与准确回执。
def expire_legacy_event_segments_without_db(
    segment_dir: Path, *, age_before: float | None, max_bytes: int, write=None, cursor: dict | None = None,
) -> dict:
    result = {
        "ok": True, "removed_segments": 0, "removed_bytes": 0, "expired_by_age": 0,
        "quarantined_segments": 0, "failed_segments": 0, "scanned_bytes": 0,
        "complete": True, "cursor": {}, "errors": [],
    }
    if age_before is None:
        return result
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("event scan byte budget must be positive")
    identity = _event_directory_identity(segment_dir)
    if identity is None:
        return result

    incoming_after = cursor.get("after", "") if isinstance(cursor, dict) and isinstance(cursor.get("after"), str) else ""
    incoming_scan = cursor.get("segment_scan") if isinstance(cursor, dict) and isinstance(cursor.get("segment_scan"), dict) else None
    incoming_retry = (
        [item for item in cursor.get("retry_segments", ()) if isinstance(item, str)]
        if isinstance(cursor, dict) and isinstance(cursor.get("retry_segments"), list)
        else []
    )

    # 函数用途: 组装截至否决时刻的可续游标与已提交进度，附加到策略否决异常上。
    def _attach_veto_state(veto: LocalEventsDeletionVetoed, *, resume_cursor: dict) -> LocalEventsDeletionVetoed:
        veto.cursor = resume_cursor
        veto.progress = {
            key: result[key]
            for key in (
                "removed_segments", "removed_bytes", "expired_by_age",
                "quarantined_segments", "failed_segments", "scanned_bytes",
            )
        }
        return veto

    # 函数用途: 进入同一原末门后复核工作目录，避免对已更换目录执行旧证明。
    def commit(operation, *, touches_quarantine=False):
        # 函数用途: 只在获准写入且目录仍一致时执行本次实际文件操作。
        def checked():
            if _event_directory_identity(segment_dir) != identity:
                raise OSError("event directory changed before commit")
            quarantine = segment_dir / EVENT_SEGMENT_QUARANTINE_DIRNAME
            if touches_quarantine and quarantine.is_symlink():
                raise OSError("event quarantine directory is a symbolic link")
            return operation()

        return checked() if write is None else write(checked)

    # 本拍刚隔离的坏段留给后续维护，隔离证据不会在同一拍被按龄删掉。
    quarantine_write = partial(commit, touches_quarantine=True)
    quarantine_details: dict = {}
    try:
        removed, size = expire_quarantined_segments(
            segment_dir, age_before, quarantine_write, details=quarantine_details,
        )
        result.update(
            removed_segments=removed, removed_bytes=size, expired_by_age=removed,
            complete=not quarantine_details.get("deferred", False) and removed < STORAGE_LANE_SLICE_ENTRIES,
        )
        changed = quarantine_details.get("changed") or []
        if changed:
            result["complete"] = False
            result["deferred_reason"] = "changed"
            result["changed_segments"] = list(changed)
            for name in changed:
                if len(result["errors"]) < STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT:
                    result["errors"].append({
                        "code": "event_quarantine_identity_changed", "path": name, "status": "changed",
                    })
    except LocalEventsDeletionVetoed as veto:
        preserved = dict(cursor) if isinstance(cursor, dict) else {}
        raise _attach_veto_state(veto, resume_cursor=preserved) from None
    except OSError as error:
        result["ok"] = False
        result["complete"] = False
        result["failed_segments"] += 1
        _record_legacy_segment_error(result, "event_quarantine_expiration_failed",
                                     EVENT_SEGMENT_QUARANTINE_DIRNAME, error)

    with _event_directory_entries(segment_dir) as entries:
        names = sorted(entry.name for entry in entries if _is_segment_entry(entry)
                       and segment_name_expired(segment_day(entry.name), age_before))
    candidates, last_done = _legacy_scan_candidates(names, incoming_after, incoming_scan, incoming_retry)
    active_scan = incoming_scan
    next_scan: dict | None = None
    unresolved: list[str] = []
    visited: set[str] = set()
    budget_exhausted = False

    for name in candidates:
        remaining = max_bytes - result["scanned_bytes"]
        if remaining <= 0:
            budget_exhausted = True
            result["complete"] = False
            break
        path = segment_dir / name
        seg_cursor = active_scan if isinstance(active_scan, dict) and active_scan.get("segment") == name else None
        active_scan = None
        observed = None
        try:
            info, _file_id = segment_file_identity(path)
            observed = event_segment_snapshot_stamp(info)
            # Q-16：段尾在窗口内即可保留；段尾已过期还不够，要在余量内续扫整段证明全部早于窗口。
            age_state, scanned = segment_tail_precheck(path, info, remaining, age_before, resuming=seg_cursor is not None)
            result["scanned_bytes"] += scanned
            age_pos = None
            if age_state == "scan":
                age_state, age_pos, scanned, _scan_id = scan_segment_max_created_at(
                    path, seg_cursor, remaining - scanned, age_before=age_before,
                )
                result["scanned_bytes"] += scanned
        except EventSegmentCorrupt as error:
            result["scanned_bytes"] += getattr(error, "scanned_bytes", 0)
            visited.add(name)
            try:
                if observed is None or _legacy_segment_stamp(path) != observed:
                    raise OSError("event segment changed after scan")
                quarantine_segment(path, str(error), quarantine_write)
            except LocalEventsDeletionVetoed as veto:
                raise _attach_veto_state(
                    veto,
                    resume_cursor=_build_legacy_next_cursor(
                        budget_exhausted=True, last_done=last_done, next_scan=None,
                        unresolved=unresolved, unvisited_retry=[r for r in incoming_retry if r not in visited],
                        complete=False,
                    ),
                ) from None
            except OSError as failure:
                result["complete"] = False
                result["failed_segments"] += 1
                unresolved.append(name)
                _record_legacy_segment_error(result, "event_segment_quarantine_failed", name, failure)
            else:
                result["quarantined_segments"] += 1
                _record_legacy_segment_error(result, "event_segment_quarantined", name, error)
            last_done = name
            continue
        except OSError as error:
            visited.add(name)
            result["complete"] = False
            result["failed_segments"] += 1
            unresolved.append(name)
            _record_legacy_segment_error(result, "event_segment_unreadable", name, error)
            last_done = name
            continue

        if age_state == "partial":
            budget_exhausted = True
            result["complete"] = False
            next_scan = age_pos
            break
        visited.add(name)
        if age_state == "changed":
            result["complete"] = False
            unresolved.append(name)
            last_done = name
            continue
        if age_state != "expired":
            last_done = name
            continue

        # LLM: 先删伴生 manifest；中断后源段仍可重新按龄举证，原语同步父目录。
        # 函数用途: 核对同一源段身份并提交它和伴生 manifest 的删除。
        def remove():
            if _legacy_segment_stamp(path) != observed:
                raise OSError("event segment changed after scan")
            unlink_file_beneath(segment_dir, (event_segment_manifest_path(path).name,))
            unlink_file_beneath(segment_dir, (name,))

        try:
            commit(remove)
        except LocalEventsDeletionVetoed as veto:
            raise _attach_veto_state(
                veto,
                resume_cursor=_build_legacy_next_cursor(
                    budget_exhausted=True, last_done=last_done, next_scan=None,
                    unresolved=unresolved, unvisited_retry=[r for r in incoming_retry if r not in visited],
                    complete=False,
                ),
            ) from None
        except OSError as error:
            result["ok"] = False
            result["complete"] = False
            result["failed_segments"] += 1
            unresolved.append(name)
            _record_legacy_segment_error(result, "event_segment_expiration_failed", name, error)
        else:
            result["removed_segments"] += 1
            result["removed_bytes"] += observed[4]
            result["expired_by_age"] += 1
        last_done = name

    unvisited_retry = [item for item in incoming_retry if item in set(names) and item not in visited]
    if unresolved or unvisited_retry:
        result["complete"] = False
    result["cursor"] = _build_legacy_next_cursor(
        budget_exhausted=budget_exhausted,
        last_done=last_done,
        next_scan=next_scan,
        unresolved=unresolved,
        unvisited_retry=unvisited_retry,
        complete=result["complete"],
    )
    return result


# LLM: Q-17：列目录时一次捕获隔离目录身份、目标段 (st_dev, st_ino, st_size) 及同代伴随文件 (st_dev, st_ino)；
#   不存在的伴随文件记为 None，防止提交前新出现的恢复文件被误删。
# 函数用途: 读取隔离目录当前页的段及伴随文件身份清单。
def _quarantine_page_entries(
    directory: Path,
) -> tuple[tuple[int, int] | None, list[tuple[str, tuple[int, int], int, tuple[tuple[str, tuple[int, int] | None], ...]]], bool]:
    dir_identity = _event_directory_identity(directory)
    if dir_identity is None:
        return None, [], False
    segments: list[tuple[str, tuple[int, int], int]] = []
    companions: dict[str, tuple[int, int]] = {}
    with _event_directory_entries(directory) as entries:
        for entry in entries:
            if _is_segment_entry(entry):
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISREG(info.st_mode):
                    segments.append((entry.name, (info.st_dev, info.st_ino), info.st_size))
            elif (entry.name.endswith(".manifest.json") or entry.name.endswith(".quarantine.json")) and entry.is_file(follow_symlinks=False):
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISREG(info.st_mode):
                    companions[entry.name] = (info.st_dev, info.st_ino)
    segments.sort(key=lambda item: item[0])
    has_more = len(segments) > STORAGE_LANE_SLICE_ENTRIES
    page = []
    for name, seg_id, size in segments[:STORAGE_LANE_SLICE_ENTRIES]:
        stem = name.removesuffix(".jsonl")
        manifest_name = stem + ".manifest.json"
        record_name = stem + ".quarantine.json"
        page.append((
            name,
            seg_id,
            size,
            ((manifest_name, companions.get(manifest_name)), (record_name, companions.get(record_name))),
        ))
    return dir_identity, page, has_more


# LLM: Q-17：在写门内重新 lstat 核对目录、目标段及全部伴随文件的 (st_dev, st_ino)；任一项已变或新现即返回 changed，
#   绝不删同 owner 刚恢复的新代文件。支持 dir_fd 的平台全程相对隔离目录 FD 校验与 unlink。
# 函数用途: 原子核验单条隔离清理意图并执行删除，返回 "removed" 或 "changed"。
def _unlink_quarantined_intent(
    segment_dir: Path,
    directory: Path,
    dir_identity: tuple[int, int],
    name: str,
    seg_identity: tuple[int, int],
    companions: tuple[tuple[str, tuple[int, int] | None], ...],
) -> str:
    use_dir_fd = _STAT_UNLINK_BY_DIR_FD and os.name != "nt"
    if use_dir_fd:
        dir_fd = open_directory_beneath(segment_dir, (EVENT_SEGMENT_QUARANTINE_DIRNAME,))
        try:
            opened = os.fstat(dir_fd)
            if not stat.S_ISDIR(opened.st_mode) or (opened.st_dev, opened.st_ino) != dir_identity:
                raise OSError("event quarantine directory changed before unlink")
            try:
                cur_seg = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                return "changed"
            if not stat.S_ISREG(cur_seg.st_mode) or (cur_seg.st_dev, cur_seg.st_ino) != seg_identity:
                return "changed"
            present_companions: list[str] = []
            for comp_name, expected_id in companions:
                try:
                    cur_comp = os.stat(comp_name, dir_fd=dir_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if expected_id is None or not stat.S_ISREG(cur_comp.st_mode) or (cur_comp.st_dev, cur_comp.st_ino) != expected_id:
                    return "changed"
                present_companions.append(comp_name)
            for comp_name in present_companions:
                try:
                    os.unlink(comp_name, dir_fd=dir_fd)
                except FileNotFoundError:
                    pass
            os.unlink(name, dir_fd=dir_fd)
            os.fsync(dir_fd)
            return "removed"
        finally:
            os.close(dir_fd)
    if _event_directory_identity(directory) != dir_identity:
        raise OSError("event quarantine directory changed before unlink")
    target = directory / name
    try:
        cur_seg = target.lstat()
    except FileNotFoundError:
        return "changed"
    if not stat.S_ISREG(cur_seg.st_mode) or (cur_seg.st_dev, cur_seg.st_ino) != seg_identity:
        return "changed"
    present_paths: list[Path] = []
    for comp_name, expected_id in companions:
        comp_path = directory / comp_name
        try:
            cur_comp = comp_path.lstat()
        except FileNotFoundError:
            continue
        if expected_id is None or not stat.S_ISREG(cur_comp.st_mode) or (cur_comp.st_dev, cur_comp.st_ino) != expected_id:
            return "changed"
        present_paths.append(comp_path)
    for comp_path in present_paths:
        comp_path.unlink(missing_ok=True)
    target.unlink()
    _sync_parent_directory(target)
    return "removed"


# LLM: 只看隔离目录里本维护命名的段；列目录时固定每项及其伴随文件 (st_dev, st_ino)，写门内核对一致再 unlink，
#   身份变更返回 changed/deferred 并完整保留新文件，每拍至多一页条目。
# 函数用途: 按龄删除隔离段，返回 (删除段数, 删除字节数)，可选在 details 写入 changed/deferred 详情。
def expire_quarantined_segments(
    segment_dir: Path, age_before: float | None, write, *, details: dict | None = None,
) -> tuple[int, int]:
    directory = segment_dir / EVENT_SEGMENT_QUARANTINE_DIRNAME
    if age_before is None:
        if details is not None:
            details.update(removed=0, removed_bytes=0, changed=[], deferred=False, status="ok")
        return 0, 0
    dir_identity, page, has_more = _quarantine_page_entries(directory)
    if dir_identity is None:
        if details is not None:
            details.update(removed=0, removed_bytes=0, changed=[], deferred=False, status="ok")
        return 0, 0
    removed = removed_bytes = 0
    changed: list[str] = []
    for name, seg_identity, size, companions in page:
        if not _quarantine_name_expired(name, age_before):
            continue
        outcome = write(partial(
            _unlink_quarantined_intent, segment_dir, directory, dir_identity, name, seg_identity, companions,
        ))
        if outcome == "removed":
            removed += 1
            removed_bytes += size
        else:
            changed.append(name)
    more_expired = has_more and bool(page) and _quarantine_name_expired(page[-1][0], age_before)
    deferred = bool(changed) or more_expired
    if details is not None:
        details.update(
            removed=removed,
            removed_bytes=removed_bytes,
            changed=changed,
            deferred=deferred,
            status="changed" if changed else ("deferred" if deferred else "ok"),
        )
    return removed, removed_bytes


# 函数用途: 隔离目录里本维护命名的段名，排序后取一页；目录不存在时为空。
def _quarantine_page(directory: Path) -> list[str]:
    with _event_directory_entries(directory) as entries:
        names = sorted(entry.name for entry in entries if _is_segment_entry(entry))
    return names[:STORAGE_LANE_SLICE_ENTRIES]


# 函数用途: 隔离段名（可带 .qN 去重后缀）按段日期是否已整体落在保留期之外。
def _quarantine_name_expired(name: str, age_before: float | None) -> bool:
    return segment_name_expired(segment_day(re.sub(r"\.q\d+\.jsonl$", ".jsonl", name)), age_before)


# LLM: 双轨审查 D-P1-7：通道预检用的只读判定，与 expire_quarantined_segments 同一页、同一命名与按龄规则；
#   常规封存段删空后，到期的隔离段要靠它唤起执行步骤，否则再也不会按龄删除。
# 函数用途: 隔离目录的当前一页里是否有已到期的段。
def quarantined_segments_due(segment_dir: Path, age_before: float | None) -> bool:
    if age_before is None:
        return False
    return any(_quarantine_name_expired(name, age_before)
               for name in _quarantine_page(segment_dir / EVENT_SEGMENT_QUARANTINE_DIRNAME))
