"""临时测量：这台机器的文件时间有多细，各种文件系统上“紧接着改一次”看不看得出来。只在实验分支上。"""
import os
import platform
import subprocess


def _count(folder):
    rows = {}
    same = 0
    for i in range(300):
        p = os.path.join(folder, f"a{i}")
        with open(p, "w") as h:
            h.write("x")
        one = os.stat(p)
        with open(p, "w") as h:
            h.write("y")
        two = os.stat(p)
        same += one.st_ctime_ns == two.st_ctime_ns
    rows["rewrite after stat"] = same
    same = 0
    for i in range(300):
        p, q = os.path.join(folder, f"b{i}"), os.path.join(folder, f"c{i}")
        open(p, "w").close()
        open(q, "w").close()
        same += os.stat(p).st_ctime_ns == os.stat(q).st_ctime_ns
    rows["two files, no stat between"] = same
    same = 0
    for i in range(300):
        d = os.path.join(folder, f"d{i}")
        os.mkdir(d)
        open(os.path.join(d, "one"), "w").close()
        open(os.path.join(d, "two"), "w").close()
        one = os.stat(d)
        os.unlink(os.path.join(d, "one"))
        two = os.stat(d)
        same += one.st_mtime_ns == two.st_mtime_ns
    rows["unlink after stat of the folder"] = same
    same = 0
    for i in range(300):
        # 被删的文件最后一次改动后没人看过它（产品写完改名就是这样），目录看过。
        d = os.path.join(folder, f"u{i}")
        os.mkdir(d)
        for n in ("one.tmp", "two"):
            fd = os.open(os.path.join(d, n), os.O_CREAT | os.O_WRONLY, 0o600)
            os.write(fd, b"x")
            os.close(fd)
        os.stat(d)
        os.rename(os.path.join(d, "one.tmp"), os.path.join(d, "one"))
        one = os.stat(d)
        os.unlink(os.path.join(d, "one"))
        two = os.stat(d)
        same += one.st_mtime_ns == two.st_mtime_ns
    rows["unlink of a file nobody looked at"] = same
    same = 0
    for i in range(300):
        d = os.path.join(folder, f"e{i}")
        os.mkdir(d)
        one = os.stat(d)
        open(os.path.join(d, "one"), "w").close()
        two = os.stat(d)
        same += one.st_mtime_ns == two.st_mtime_ns
    rows["new name after stat of the folder"] = same
    same = 0
    for i in range(300):
        d = os.path.join(folder, f"f{i}")
        os.mkdir(d)
        for n in ("one", "one.tmp"):
            open(os.path.join(d, n), "w").close()
        one = os.stat(d)
        os.rename(os.path.join(d, "one.tmp"), os.path.join(d, "one"))
        two = os.stat(d)
        same += one.st_mtime_ns == two.st_mtime_ns
    rows["rename after stat of the folder"] = same
    return rows


def test_measure_tick(tmp_path, capsys):
    ram = "/dev/shm/cg_tick"
    os.makedirs(ram, exist_ok=True)
    img, mnt = "/dev/shm/cg.img", "/tmp/cg_mnt"
    os.makedirs(mnt, exist_ok=True)
    out = [f"CG kernel {platform.release()}"]
    for c in (["truncate", "-s", "600M", img], ["mkfs.ext4", "-q", "-F", img], ["sudo", "mount", "-o", "loop", img, mnt],
              ["sudo", "chmod", "1777", mnt]):
        r = subprocess.run(c, capture_output=True, text=True)
        if r.returncode:
            out.append(f"CG {c[0]} rc={r.returncode} {r.stderr.strip()[:120]}")
    for name, folder in (("disk ext4", str(tmp_path)), ("tmpfs", ram), ("ext4 in memory", mnt)):
        for k, v in _count(folder).items():
            out.append(f"CG {name:15} {k:34} same time {v} of 300")
    with capsys.disabled():
        print("\n" + "\n".join(out), flush=True)
