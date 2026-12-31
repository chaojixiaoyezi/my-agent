"""R11 宿主盘点：只用自己启动的子进程和临时假安装目录；显式 pids 限定范围，不读他人进程。"""
from __future__ import annotations

import logging
import os
import secrets
import select
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.common import runtime_process_discovery as fence

pytestmark = pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="needs libproc or /proc")

REAL = Path(sys.executable).resolve(strict=True)
BODY = "import sys, time; sys.stdout.write('ready\\n'); sys.stdout.flush(); sys.stdin.read()"


@pytest.fixture
def install(tmp_path):
    root = tmp_path.resolve(strict=True) / "install"
    for name in ("runtime-0.3.0-a", "runtime-0.3.0-b"):
        (root / name / "bin").mkdir(parents=True)
        (root / name / "bin" / "python3").symlink_to(REAL)
    stamp = root / "runtime-0.3.0-b" / "my-agent-release.json"
    stamp.write_text("{}")
    os.utime(stamp, ns=(1_000_000_000, 1_000_000_000))
    layout = fence.RuntimeLayout(root / "runtime-0.3.0-b", root, shared_python=REAL,
                                 known=(root / "runtime-0.3.0-a",))
    return root, layout


@contextmanager
def child(executable: Path, sentinels: list[str]):
    arg, env = secrets.token_hex(16), secrets.token_hex(16)
    sentinels.extend((arg, env))
    proc = subprocess.Popen([str(executable), "-c", BODY, arg], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin", "R11_SENTINEL": env})
    try:
        assert select.select([proc.stdout], [], [], 20)[0] and proc.stdout.readline() == b"ready\n"
        yield proc
    finally:
        proc.stdin.close()
        proc.wait(timeout=20)
        proc.stdout.close()


def _scan(layout, pid):
    # 生产路径：HostInventory，不交接 Popen；pids 只把范围限定为自己的子进程。
    return fence.discover_runtime_processes(layout, inventory_factory=fence.HostInventory, pids={pid})


def _clean(sentinels, caplog, *items):
    text = " ".join([caplog.text, *(repr(i) for i in items), *(str(i) for i in items)])
    return not any(s in text for s in sentinels)


def test_old_runtime_found_without_inventory_or_handover(install, caplog):
    root, layout = install
    sentinels: list[str] = []
    caplog.set_level(logging.DEBUG)
    with child(root / "runtime-0.3.0-a" / "bin" / "python3", sentinels) as proc:
        result = _scan(layout, proc.pid)
    assert result.status == "old_runtime_alive"
    assert [(p.pid, p.kind, p.reason, p.runtime_path) for p in result.old] == [
        (proc.pid, "old_runtime", "argv_path", Path("runtime-0.3.0-a"))]
    assert _clean(sentinels, caplog, result, result.next_action)


def test_target_runtime_is_ready(install, caplog):
    root, layout = install
    sentinels: list[str] = []
    with child(root / "runtime-0.3.0-b" / "bin" / "python3", sentinels) as proc:
        result = _scan(layout, proc.pid)
    assert result.status == "ready" and [p.kind for p in result.targets] == ["target"]
    assert _clean(sentinels, caplog, result)


def test_current_started_before_release_is_old(install, caplog):
    root, layout = install
    (root / "current").symlink_to(root / "runtime-0.3.0-a")
    stamp = root / "runtime-0.3.0-b" / "my-agent-release.json"
    sentinels: list[str] = []
    with child(root / "current" / "bin" / "python3", sentinels) as proc:
        (root / "current").unlink()
        (root / "current").symlink_to(root / "runtime-0.3.0-b")
        os.utime(stamp, ns=(time.time_ns(), time.time_ns()))
        result = _scan(layout, proc.pid)
    assert result.status == "old_runtime_alive"
    assert [p.reason for p in result.old] == ["started_before_release"]
    assert _clean(sentinels, caplog, result)


def test_foreign_python_does_not_block(install, tmp_path, caplog):
    _, layout = install
    dev = tmp_path / "devvenv" / "bin"
    dev.mkdir(parents=True)
    (dev / "python3").symlink_to(REAL)
    sentinels: list[str] = []
    with child(dev / "python3", sentinels) as proc:
        result = _scan(layout, proc.pid)
    assert result.status == "ready" and result.foreign_pids == (proc.pid,)
    assert _clean(sentinels, caplog, result)


def test_bare_shared_interpreter_blocks(install, caplog):
    _, layout = install
    sentinels: list[str] = []
    with child(REAL, sentinels) as proc:
        result = _scan(layout, proc.pid)
    assert result.status == "unattributed" and [pid for pid, _ in result.unattributed] == [proc.pid]
    assert _clean(sentinels, caplog, result)


def test_pid_gone_mid_scan_is_skipped(install, monkeypatch):
    _, layout = install
    done = subprocess.Popen([str(REAL), "-c", "pass"])
    done.wait(timeout=20)
    gone, own = done.pid, os.getpid()
    # 盘点列出了一个随后退出的 PID：跳过它，不让整次扫描变成不可见。
    monkeypatch.setattr(fence._BirthInventory, "pids", lambda self: [own, gone])
    result = fence.discover_runtime_processes(layout, inventory_factory=fence.HostInventory, pids={own, gone})
    # 自身 argv[0] 是否为绝对路径取决于启动方式，可能是 foreign_python 或 unattributed；关键是不因退出变不可见。
    assert result.status in ("ready", "unattributed")
    assert gone not in result.foreign_pids and gone not in [pid for pid, _ in result.unattributed]
    assert own in result.foreign_pids or own in [pid for pid, _ in result.unattributed]


def test_host_inventory_reads_arguments_only_for_managed_interpreters(install, monkeypatch):
    _, layout = install
    calls = []
    original = fence.NativeInventory._arguments

    def spy(self, pid, *args, **kwargs):
        calls.append(pid)
        return original(self, pid, *args, **kwargs)

    monkeypatch.setattr(fence.NativeInventory, "_arguments", spy)
    other = subprocess.Popen(["/bin/sleep", "20"])
    try:
        result = fence.discover_runtime_processes(layout, inventory_factory=fence.HostInventory,
                                                  pids={other.pid})
    finally:
        other.kill()
        other.wait(timeout=20)
    assert result.status == "ready" and calls == []


@pytest.mark.parametrize(("command", "status"), [(["/bin/sleep", "20"], "ready"), ([str(REAL), "-c", BODY], "visibility_unknown")])
def test_unreadable_executable_blocks_only_when_named_like_python(install, monkeypatch, command, status):
    # 路径不可读（如被替换的应用二进制）时，只凭内核短名分流：非解释器名跳过，解释器名继续阻断。
    _, layout = install
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    real = fence.NativeInventory.executable

    def unreadable(self, pid):
        if pid == proc.pid:
            raise OSError("visibility_unknown")
        return real(self, pid)

    monkeypatch.setattr(fence.NativeInventory, "executable", unreadable)
    try:
        if command[0] != "/bin/sleep":
            assert select.select([proc.stdout], [], [], 20)[0] and proc.stdout.readline() == b"ready\n"
        result = fence.discover_runtime_processes(layout, inventory_factory=fence.HostInventory, pids={proc.pid})
    finally:
        proc.kill()
        proc.wait(timeout=20)
        proc.stdin.close()
        proc.stdout.close()
    assert result.status == status


# 函数用途: 系统升级换掉解释器文件后，还没重启的程序照原来的位置归属：安装目录以外的不挡，旧版目录里的仍是旧版。
@pytest.mark.skipif(sys.platform != "linux", reason="only Linux keeps the place of a replaced program")
@pytest.mark.parametrize(("place", "status"), [("elsewhere/bin/python3.10", "ready"),
                                               ("install/runtime-0.3.0-c/bin/python3", "old_runtime_alive")])
def test_program_whose_interpreter_was_replaced_is_placed_where_it_was(install, tmp_path, place, status):
    _, layout = install
    interpreter = tmp_path.resolve(strict=True) / place
    interpreter.parent.mkdir(parents=True)
    shutil.copy(Path("/bin/sh").resolve(strict=True), interpreter)
    proc = subprocess.Popen([str(interpreter), "-c", "echo ready; read line"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        assert select.select([proc.stdout], [], [], 20)[0] and proc.stdout.readline() == b"ready\n"
        interpreter.unlink()
        assert os.readlink(f"/proc/{proc.pid}/exe").endswith(" (deleted)")
        result = _scan(layout, proc.pid)
    finally:
        proc.stdin.close()
        proc.wait(timeout=20)
        proc.stdout.close()
    assert (result.status, result.waiting_for) == (status, () if status == "ready" else (proc.pid,))


# 外部程序：入口在安装目录以外，读到标准输入关闭为止。带 child 时再起一个多进程工人那样的 -c 子进程，把它的 PID 报出来。
SERVICE = """import os, subprocess, sys
pid = os.getpid()
if "child" in sys.argv:
    worker = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    pid = worker.pid
print(pid, flush=True)
sys.stdin.read()
"""


@contextmanager
def _service(command, cwd):
    proc = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        assert select.select([proc.stdout], [], [], 20)[0]
        yield int(proc.stdout.readline())
    finally:
        proc.stdin.close()
        proc.wait(timeout=20)
        proc.stdout.close()


@pytest.mark.skipif(sys.platform != "linux", reason="the entry of a borrower is read from /proc")
@pytest.mark.parametrize("arguments", [["{service}"], ["service.py", "--port", "1"], ["-u", "-X", "utf8", "service.py"],
                                       ["-um", "service"], ["service.py", "child"]])
def test_program_that_only_borrows_our_python_does_not_block(install, tmp_path, arguments):
    root, layout = install
    outside = tmp_path / "service"
    outside.mkdir()
    (outside / "service.py").write_text(SERVICE)
    command = [str(root / "runtime-0.3.0-a" / "bin" / "python3"),
               *(item.format(service=outside / "service.py") for item in arguments)]
    with _service(command, outside) as pid:
        result = _scan(layout, pid)
    assert (result.status, result.old, result.foreign_pids) == ("ready", (), (pid,))


@pytest.mark.skipif(sys.platform != "linux", reason="the entry of a borrower is read from /proc")
@pytest.mark.parametrize("place", ["data", "linked data", "names our package"])
def test_program_of_this_installation_still_blocks(install, tmp_path, place):
    root, layout = install
    folder = tmp_path / "elsewhere"
    folder.mkdir()
    if place == "data":
        folder = root / "data"
        folder.mkdir()
    elif place == "linked data":
        (root / "data").symlink_to(folder)
    (folder / "service.py").write_text(SERVICE)
    extra = ["agent_py_agent"] if place == "names our package" else []
    command = [str(root / "runtime-0.3.0-a" / "bin" / "python3"), "service.py", *extra]
    with _service(command, folder) as pid:
        result = _scan(layout, pid)
    assert result.status == "old_runtime_alive" and [item.pid for item in result.old] == [pid]
