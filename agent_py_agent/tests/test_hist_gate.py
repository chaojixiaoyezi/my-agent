"""用两种历史量校准原生门禁，独立运行的计数对象与 pytest 进程隔离。"""

import subprocess
import sys
import threading
from io import StringIO
from pathlib import Path


# 函数用途: 顺序遍历旧记录作为反例，校准真实文件调用是否不漏计。
def scan_finished(folder: Path) -> None:
    for path in folder.iterdir():
        path.stat()


# 函数用途: 直接定位发生变化的文件，历史里另有坏行也不影响读取。
def read_current(folder: Path) -> None:
    assert (folder / "current").read_bytes() == b"ready"


# 函数用途: 在两个新进程中只打开指定的本地合成文件。
def measure_sample(folder: Path) -> None:
    for action in (scan_finished, read_current):
        worker = threading.Thread(name="history-worker", target=action, args=(folder,))
        worker.start()
        worker.join()


# 函数用途: 验证每次调用都计数，重启后仍能区分按键访问和全扫。
def test_native_history_gate(tmp_path):
    import pytest

    if sys.platform not in {"darwin", "linux"}:
        pytest.skip("原生计数支持 macOS 和 Linux")
    from scripts.history_gate.compare import write_comparison
    from scripts.history_gate.counter import CounterFile, compile_counter

    library = compile_counter(tmp_path)
    profiles = []
    for size in (200, 2000):
        folder = tmp_path / str(size)
        folder.mkdir()
        for i in range(size):
            (folder / str(i)).write_bytes(b"broken" if i == 1 else b"finished")
        (folder / "current").write_bytes(b"ready")
        with CounterFile(tmp_path, library) as counter:
            with counter.phase("idle"):
                subprocess.run([sys.executable, "-I", "-B", __file__, str(folder)], check=True,
                               env={"HOME": str(tmp_path), **counter.env})
            rows = counter.rows()["idle"]
        profiles.append(rows)
        calls = sum(n for thread, place, n in rows if thread == "history-worker" and place.endswith(":scan_finished"))
        assert calls >= size + 1
    small, large = profiles
    fixed = [[row for row in rows if row[1].endswith(":read_current")] for rows in profiles]
    assert fixed[0] and sum(row[2] for row in fixed[0]) > 0

    # 函数用途: 将两组非空的原生实测计数送入同一个四阶段比较入口。
    def profile(size, rows):
        return {"conversations": size, "counts": dict.fromkeys(("idle", "plain", "tool", "terminal"), rows)}

    assert write_comparison(profile(200, fixed[0]), profile(2000, fixed[1]), 4, StringIO()) == 0
    output = StringIO()
    assert write_comparison(profile(200, small), profile(2000, large), 4, output) == 1
    assert any(":scan_finished" in line and line.endswith("是") for line in output.getvalue().splitlines())


if __name__ == "__main__":
    measure_sample(Path(sys.argv[1]))
