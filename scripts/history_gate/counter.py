"""构建并读取只属于一次网关试验的原生文件调用计数。"""

import mmap
import os
import re
import struct
import subprocess
import sys
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

# 文件头依次为阶段、进程、丢失数和总调用数。
_HEADER = struct.Struct("=4Q")
# 与 C 的 Place 对齐，每个槽 1 KiB。同一调用路径只保存一份路径样例。
_SLOT = struct.Struct("=4Q64s24s168s736s")
# 阶段编号 0 关闭记录。两次提问分别记账，不能在计数槽里提前相加。
QUESTIONS = ("first", "plain", "tool", "tools5", "terminal", "feishu")
_PHASES = ("warm", "idle", *(f"{name}.{n}" for name in QUESTIONS for n in (1, 2)))


# 函数用途: 用当前平台的动态加载约定构建计数库。
def compile_counter(folder: Path) -> Path:
    if sys.platform == "darwin":
        flags = ["-dynamiclib", "-undefined", "dynamic_lookup"]
        output = folder / "counter.dylib"
    elif sys.platform == "linux":
        flags = ["-shared", "-fPIC"]
        output = folder / "counter.so"
    else:
        raise ValueError(f"文件调用计数仅支持 macOS 和 Linux，收到 {sys.platform}")
    subprocess.run(["cc", "-std=c11", "-O2", "-Wall", "-Wextra", *flags, str(Path(__file__).with_suffix(".c")),
                    "-o", str(output), "-ldl", "-pthread"], check=True)
    return output


# 函数用途: 解析固定宽度、零终止的标签。
def _label(raw):
    return raw.partition(b"\0")[0].decode("utf-8", "replace")


class CounterFile:
    # 函数用途: 仅把预加载变量交给被测 Python，保留每个原生线程的原始计数。
    def __init__(self, folder: Path, library: Path):
        self.path = folder / "calls.map"
        variable = "DYLD_INSERT_LIBRARIES" if sys.platform == "darwin" else "LD_PRELOAD"
        self.env = {variable: str(library), "HISTORY_GATE_COUNTER": str(self.path)}
        self.detail = []
        self.totals = Counter()

    # 函数用途: 独占创建一份临时稀疏文件，大小与历史量无关。
    def __enter__(self):
        with self.path.open("x+b") as file:
            os.fchmod(file.fileno(), 0o600)
            file.truncate(_HEADER.size + 262144 * _SLOT.size)
            self.mapping = mmap.mmap(file.fileno(), 0)
        return self

    # 函数用途: 用完立即释放本次临时映射。
    def __exit__(self, exc_type, exc, tb):
        self.mapping.close()
        self.path.unlink()

    # 函数用途: 开关测量窗口，异常退出也不会把停机归到最后一问。
    @contextmanager
    def phase(self, name):
        struct.pack_into("=Q", self.mapping, 0, _PHASES.index(name) + 1)
        try:
            yield
        finally:
            struct.pack_into("=Q", self.mapping, 0, 0)

    # 函数用途: 网关还在运行时读到目前为止的总调用数，只用来看它是否已经静下来。
    def so_far(self):
        return _HEADER.unpack_from(self.mapping)[3]

    # 函数用途: 进程退出后核实每次调用只入账一次，再按函数汇总含子调用的次数。
    def rows(self):
        phase, pid, lost, seen = _HEADER.unpack_from(self.mapping)
        if phase or not pid or lost or not seen:
            raise RuntimeError(f"文件调用计数不完整，阶段 {phase}，进程 {pid}，丢失 {lost}，总数 {seen}")
        self.detail.clear()
        self.totals.clear()
        counts = {name: Counter() for name in _PHASES}
        for offset in range(_HEADER.size, len(self.mapping), _SLOT.size):
            if not struct.unpack_from("=Q", self.mapping, offset)[0]:
                continue
            _, calls, tid, number, name, op, path, stack = _SLOT.unpack_from(self.mapping, offset)
            if not 1 <= number <= len(_PHASES) or not calls:
                raise ValueError(f"位置 {offset} 的调用记录未完整发表")
            group = _PHASES[number - 1]
            thread = _label(name)
            frames = _label(stack).splitlines()
            self.detail.append([group, tid, thread, _label(op), _label(path), frames, calls])
            self.totals[group] += calls
            # 调度到同池的不同工位不应造成回归。原生线程编号、全名和调用种类保留在明细。
            pool = re.sub(r"[-_]\d+$", "", thread) or "(主线程)"
            counts[group][pool, "(全部调用)"] += calls
            for place in set(frames) or {"(原生)/" + _label(op)}:
                counts[group][pool, place] += calls
        if seen != self.totals.total():
            raise ValueError(f"计数槽合计 {self.totals.total()} 与原生计数 {seen} 不符，拒绝比较")
        return {phase: [[thread, place, n] for (thread, place), n in sorted(values.items())]
                for phase, values in counts.items()}
