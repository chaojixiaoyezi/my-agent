"""临时测量：这台机器一次落盘要多久。只在实验分支上，不进主线。"""
import os
import shutil
import sqlite3
import statistics
import time


def _show(name, xs):
    xs = sorted(xs)
    return (f"{name}: n={len(xs)} median={statistics.median(xs):.2f}ms p90={xs[int(len(xs) * .9)]:.2f} "
            f"p99={xs[int(len(xs) * .99)]:.2f} max={xs[-1]:.2f}")


def _append(folder, n):
    out, path = [], os.path.join(folder, "cg_sync.bin")
    with open(path, "wb") as h:
        for _ in range(n):
            h.write(b"x" * 4096)
            h.flush()
            t = time.perf_counter()
            os.fsync(h.fileno())
            out.append((time.perf_counter() - t) * 1000)
    os.unlink(path)
    return out


def _replace(folder, n):
    """和产品写 JSON 一样：写新文件、落盘、改名、目录落盘。"""
    out, path = [], os.path.join(folder, "cg_json")
    fd = os.open(folder, os.O_RDONLY)
    for i in range(n):
        with open(path + ".tmp", "wb") as h:
            h.write(b"y" * 900)
            h.flush()
            t = time.perf_counter()
            os.fsync(h.fileno())
            os.rename(path + ".tmp", path)
            os.fsync(fd)
            out.append((time.perf_counter() - t) * 500)
    os.close(fd)
    os.unlink(path)
    return out


def _sqlite(folder, n):
    out, path = [], os.path.join(folder, "cg.db")
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("CREATE TABLE t(a)")
    for i in range(n):
        t = time.perf_counter()
        conn.execute("INSERT INTO t VALUES(?)", (i,))
        out.append((time.perf_counter() - t) * 1000)
    conn.close()
    os.unlink(path)
    return out


def test_measure_disk(tmp_path, capsys):
    ram = "/dev/shm/cg_measure"
    os.makedirs(ram, exist_ok=True)
    lines = ["", f"CG cpu={os.cpu_count()} mem={[x for x in open('/proc/meminfo') if x.startswith(('MemTotal', 'MemAvail'))]}"]
    for folder in (str(tmp_path), ram):
        usage = shutil.disk_usage(folder)
        lines.append(f"CG {folder} total={usage.total >> 30}G free={usage.free >> 30}G")
        lines += ["CG   " + _show("append", _append(folder, 600)), "CG   " + _show("replace/2", _replace(folder, 600)),
                  "CG   " + _show("sqlite commit", _sqlite(folder, 600))]
    mounts = [x.split()[:4] for x in open("/proc/mounts") if x.split()[1] in ("/", "/tmp", "/dev/shm", "/mnt")]
    lines += ["CG mount " + " ".join(m) for m in mounts]
    shutil.rmtree(ram)
    with capsys.disabled():
        print("\n".join(lines), flush=True)
