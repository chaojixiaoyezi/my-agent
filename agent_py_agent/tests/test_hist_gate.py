"""用两种历史量校准原生门禁，独立运行的计数对象与 pytest 进程隔离。"""

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from pathlib import Path


# 函数用途: 顺序遍历旧记录作为反例，校准真实文件调用是否不漏计。
def scan_finished(folder: Path) -> None:
    for path in folder.iterdir():
        path.stat()


# 函数用途: 直接定位发生变化的文件，历史里另有坏行也不影响读取。
def read_current(folder: Path) -> None:
    assert (folder / "1").read_bytes() == b"broken"
    assert not (folder / "missing").exists()
    with (folder / "current").open("rb") as current:
        assert os.pread(current.fileno(), 5, 0) == b"ready"


# 函数用途: 在两个新进程中只打开指定的本地合成文件。
def measure_sample(folder: Path) -> None:
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="hist-io") as pool:
        pool.submit(scan_finished, folder).result()
        pool.submit(read_current, folder).result()


# 函数用途: 验证每次调用都计数，重启后仍能区分按键访问和全扫。
def test_native_history_gate(tmp_path):
    import pytest

    if sys.platform not in {"darwin", "linux"}:
        pytest.skip("原生计数支持 macOS 和 Linux")
    from scripts.history_gate.compare import write_comparison
    from scripts.history_gate.counter import CounterFile, compile_counter
    from scripts.history_gate.seed import check_log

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
            assert sum(n for _, place, n in rows if place == "(全部调用)") == counter.totals["idle"]
            assert any(op in ("pread", "pread64") and count == 1 and "test_hist_gate.py:read_current" in frames
                       for _, _, _, op, _, frames, count in counter.detail)
        profiles.append(rows)
        calls = sum(n for thread, place, n in rows if thread == "hist-io" and place.endswith(":scan_finished"))
        assert calls >= size + 1
        log = folder / "gateway.log"
        stopped = '[gateway-owner-maintenance] {"failed": 0}\n[gateway-run] status=stopped drain_complete=true\n'
        log.write_text(stopped, encoding="utf-8")
        check_log(log)
        log.write_text('[gateway-owner-maintenance] {"failed": 1}\n' + stopped, encoding="utf-8")
        with pytest.raises(RuntimeError, match='"failed": 1'):
            check_log(log)
    small, large = profiles
    fixed = [[row for row in rows if row[1].endswith(":read_current")] for rows in profiles]
    assert fixed[0] and sum(row[2] for row in fixed[0]) > 0

    # 函数用途: 将两组非空的原生实测计数送入同一个四阶段比较入口。
    def profile(size, rows):
        return {"conversations": size, "counts": dict.fromkeys(("idle", "plain", "tool", "terminal"), rows)}

    assert write_comparison(profile(200, fixed[0]), profile(2000, fixed[1]), 4, StringIO()) == 0
    a, b = profile(200, fixed[0]), profile(2000, fixed[1])
    a.update(feishu=fixed[0], warm=small)
    b.update(feishu=fixed[1], warm=large)
    startup = StringIO()
    assert write_comparison(a, b, 4, startup) == 0
    assert any(":scan_finished" in line and line.endswith("仅观察") for line in startup.getvalue().splitlines())
    a.update(feishu=small)
    b.update(feishu=large)
    assert write_comparison(a, b, 4, StringIO()) == 1
    output = StringIO()
    assert write_comparison(profile(200, small), profile(2000, large), 4, output) == 1
    assert any(":scan_finished" in line and line.endswith("是") for line in output.getvalue().splitlines())


if __name__ == "__main__":
    measure_sample(Path(sys.argv[1]))
