"""Single-instance deployment evidence, with fake proc roots and self-launched cooperative children."""
from __future__ import annotations

import ctypes
import errno
import os
import select
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import runtime_file_paths as files
from agent_py_agent.agent.common import runtime_process_discovery as fence
from agent_py_agent.agent.common.process_identity import process_birth


@pytest.fixture
def layout(tmp_path):
    target = tmp_path / "installed here/runtime-current"
    target.mkdir(parents=True)
    stamp = target / "my-agent-release.json"
    stamp.write_text("{}")
    os.utime(stamp, ns=(1_000_000_000, 1_000_000_000))
    releases = tmp_path / "releases"
    return fence.RuntimeLayout(target, target.parent, releases, Path("/opt/shared/python3.14t"),
                               (target.parent / "runtime-previous", releases / "old"))


def _linux_source(monkeypatch, tmp_path):
    # No global change to sys.platform; no native calls or host proc files on this path.
    proc = tmp_path / "synthetic-proc"
    entry = proc / "42"
    entry.mkdir(parents=True)
    (entry / "exe").symlink_to("/opt/shared/python3.14t")
    (entry / "stat").write_text("42 (fake ) name) S " + "0 " * 18 + "101 0\n")
    monkeypatch.setattr(fence, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(fence, "time", SimpleNamespace(
        time_ns=lambda: 0, clock_gettime_ns=lambda _: 0, CLOCK_BOOTTIME=1))
    source = fence.NativeInventory({42: 101})
    source._proc = proc
    source._ticks = 100
    return entry / "maps", source


def _row(path):
    return b"8000-9000 r-xp 0000 08:01 1    " + os.fsencode(path) + b"\n"


@pytest.mark.parametrize("case,status", [
    ("old", "old_runtime_alive"), ("current", "ready"), ("old_and_new", "old_runtime_alive"),
    ("pre_stamp", "old_runtime_alive"), ("unrelated", "unattributed"), ("short", "inventory_gap"),
    ("unreadable", "visibility_unknown"), ("inactive", "inventory_gap"), ("pid_reused", "identity_changed"),
    ("mismatch_uid", "visibility_unknown"), ("unknown_origin", "unattributed"),
    ("deleted", "inventory_gap"), ("bad_birth", "inventory_gap"),
])
def test_linux_scoped_parser(layout, monkeypatch, tmp_path, case, status):
    maps, source = _linux_source(monkeypatch, tmp_path)
    old = layout.local_root / "runtime-previous"
    current = layout.target / "lib/python3.14t/site-packages/compiled.so"
    sample = _row("[heap]") + _row("") + _row("/outside/other.so")
    if case not in {"unrelated", "unknown_origin"}:
        sample += _row(current) * 2
    if case in {"old", "old_and_new"}:
        sample = (sample if case == "old_and_new" else b"") + _row(old / "lib/extension with spaces.so")
    elif case == "pre_stamp":
        os.utime(layout.target / "my-agent-release.json", ns=(2_000_000_000, 2_000_000_000))
    elif case == "inactive":
        sample = b""
    elif case == "unrelated":
        sample += _row(str(layout.local_root) + "-copy/runtime-previous/loaded.so")
    elif case == "short":
        sample += b"malformed"
    elif case == "pid_reused":
        source._managed[42] = 99
    elif case == "mismatch_uid":
        source.uid += 1
    elif case == "bad_birth":
        (maps.parent / "stat").write_text("42 ()")
    elif case == "deleted":
        sample += _row(str(current) + " (deleted)")
    if case != "unreadable":
        maps.write_bytes(sample)
    result = fence.discover_runtime_processes(layout, inventory_factory=lambda: source)
    assert result.status == status
    if status == "ready":
        assert result.targets == (fence.RuntimeProcess(42, 1_010_000_000, Path(layout.target.name), "target", "mapped_file"),)
    elif status == "old_runtime_alive":
        assert len(result.old) == 1 and not result.targets
        assert result.old[0].runtime_path == Path((layout.target if case == "pre_stamp" else old).name)
        assert result.old[0].reason == ("started_before_release" if case == "pre_stamp" else "mapped_file")
    else:
        assert not result.targets and not result.old


def test_old_mapping_overrides_managed_target_and_birth_is_checked_after(layout, monkeypatch, tmp_path):
    maps, source = _linux_source(monkeypatch, tmp_path)
    maps.write_bytes(_row(layout.releases / "old/lib/ext.so"))

    def launch(pid, birth):
        return (layout.target / "bin/python3",)

    result = fence.discover_runtime_processes(layout, inventory_factory=lambda: source, launch_paths=launch)
    assert result.status == "old_runtime_alive" and result.old[0].runtime_path == Path("old")
    original = source.file_evidence

    def change_while_reading(pid, active):
        prefixes = original(pid, active)
        (maps.parent / "stat").write_text("42 (new) S " + "0 " * 18 + "102 0\n")
        return prefixes

    monkeypatch.setattr(source, "file_evidence", change_while_reading)
    result = fence.discover_runtime_processes(layout, inventory_factory=lambda: source, launch_paths=launch)
    assert result.status == "identity_changed" and not result.old and not result.targets


def test_missing_scope_never_queries_host(layout, monkeypatch):
    monkeypatch.setattr(fence.NativeInventory, "start_ns", lambda *_: pytest.fail("not scoped"))
    assert fence.discover_runtime_processes(layout).status == "inventory_gap"


@pytest.mark.parametrize("case", ["valid", "short", "denied", "stuck", "unknown", "first_einval"])
def test_darwin_memory_regions(layout, case):
    assert ctypes.sizeof(files._Region) == 1272
    current = layout.target / "lib/extension.so"

    def query(pid, flavor, cursor, pointer, size):
        assert (pid, flavor) == (23, 8)
        if cursor == 4096 and case == "short":
            return size - 1
        if cursor == 4096 and case == "denied":
            ctypes.set_errno(errno.EPERM)
            return 0
        if cursor >= 8192 or case == "first_einval":
            ctypes.set_errno(errno.EINVAL)
            return 0
        region = pointer._obj
        region.address = 0 if case == "stuck" else cursor
        region.length = 4096
        if cursor:
            region.vnode.kind = 1
            if case != "unknown":
                region.vnode.path = os.fsencode(current)
        return size

    paths = files._region_paths(23, query)
    if case == "valid":
        assert files.runtime_prefixes(paths, layout) == (layout.target,)
    else:
        with pytest.raises(ValueError if case == "stuck" else OSError):
            files.runtime_prefixes(paths, layout)


@pytest.mark.parametrize("case", ["valid", "full", "short", "denied", "invalid", "missing"])
def test_darwin_vnode_filter_and_truncation(layout, case):
    assert ctypes.sizeof(files._OpenPath) == 1200
    calls = []

    def query(pid, flavor, arg, table, size):
        assert (pid, flavor, arg) == (23, 1, 0)
        calls.append(size)
        if len(calls) == 1 or case == "full":
            return size
        if case == "denied":
            ctypes.set_errno(errno.EPERM)
            return 0
        table[0].kind = 2  # socket; must not query any details
        table[1].kind, table[1].fd = 1, 91
        return 15 if case == "invalid" else 16

    def fd_query(pid, fd, flavor, pointer, size):
        assert (pid, fd, flavor) == (23, 91, 2)
        if case != "missing":
            pointer._obj.vnode.path = os.fsencode(layout.releases / "older/runtime/lib/example.so")
        return size - 1 if case == "short" else size

    paths = files._open_paths(23, query, fd_query)
    if case == "valid":
        assert files.runtime_prefixes(paths, layout) == (layout.releases / "older",)
        assert len(calls) == 2
    else:
        with pytest.raises(ValueError if case in {"full", "invalid"} else OSError):
            files.runtime_prefixes(paths, layout)


@pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="requires native paths")
@pytest.mark.parametrize("case", ["mapping_old", "mapping_target", "fd_old"])
def test_own_child_with_no_launcher_evidence(layout, case):
    if case == "fd_old" and sys.platform != "darwin":
        pytest.skip("only Darwin has the vnode query")
    prefix = layout.target if case == "mapping_target" else layout.local_root / "runtime-previous"
    file = prefix / "lib/fixture"
    file.parent.mkdir(parents=True)
    file.write_bytes(b"x" * 4096)
    body = """
import mmap, sys
f = open(sys.argv[1], 'rb')
if sys.argv[2] != 'fd_old':
    mapping = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ, trackfd=False)
    f.close()
print('ok', flush=True)
sys.stdin.buffer.read(1)
"""
    layout = replace(layout, shared_python=Path(sys.executable).resolve(strict=True))
    env = {"HOME": str(prefix), "PYTHONDONTWRITEBYTECODE": "1"}
    child = subprocess.Popen([sys.executable, "-c", body, str(file), case], env=env, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        assert select.select([child.stdout], [], [], 10)[0]
        assert child.stdout.readline() == b"ok\n"
        source = fence.NativeInventory({child.pid: process_birth(child.pid)})
        result = fence.discover_runtime_processes(layout, inventory_factory=lambda: source)
        if case == "mapping_target":
            assert result.status == "ready"
            assert result.targets[0].runtime_path == Path(prefix.name)
            assert result.targets[0].reason == "mapped_file"
        else:
            assert result.status == "old_runtime_alive"
            assert result.old[0].runtime_path == Path(prefix.name)
            assert result.old[0].reason == ("open_fd" if case == "fd_old" else "mapped_file")
    finally:
        child.stdin.close()
        child.stdout.close()
        child.stderr.close()
        assert child.wait(timeout=15) == 0
