"""模拟“另一进程改文件”时用：外部改动要落在比上一次写入更晚的文件时钟刻度里。"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path


def wait_for_later_tick(path: Path) -> None:
    """等到新写的文件时间晚于这个文件或目录现在的时间，再由用例当“另一进程”去改它。

    产品按文件时间判断有没有外部改动，目前保证的是：晚至少一个刻度（1 到 4 毫秒）的改动一定看得到。
    """
    seen = path.stat()
    with tempfile.NamedTemporaryFile() as probe:
        while os.stat(probe.name).st_mtime_ns <= max(seen.st_mtime_ns, seen.st_ctime_ns):
            os.utime(probe.name)
