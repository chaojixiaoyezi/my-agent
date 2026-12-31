"""Only synthetic records; the real child probe lives outside the package."""
from __future__ import annotations

import logging
import os
import secrets
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import runtime_process_discovery as fence
from agent_py_agent.agent.common.runtime_launch_paths import Evidence, consume_arguments


def test_other_executable_touches_no_launch_evidence(tmp_path):
    target = tmp_path / "runtime-current"
    target.mkdir()
    (target / "my-agent-release.json").write_text("{}")
    layout = fence.RuntimeLayout(target, tmp_path)
    calls = []

    class Inventory:
        def pids(self):
            return [11]

        def start_ns(self, pid):
            return 1

        def executable(self, pid):
            return Path("/opt/other/bin/python3")

    def launch(*_):
        calls.append("unexpected")

    result = fence.discover_runtime_processes(layout, launch_paths=launch, inventory_factory=Inventory)
    assert result.status == "ready"
    assert not calls


def test_direct_executable_keeps_only_folder(tmp_path):
    layout = fence.RuntimeLayout(tmp_path / "runtime-new", tmp_path)
    item = fence.classify_runtime_process(layout, 2, 17, 3, layout.target / "bin/python3", None)
    assert item.runtime_path == Path("runtime-new")
    assert item.reason == "exec_path"


@pytest.fixture
def layout(tmp_path):
    target = tmp_path / "install/runtime-current"
    target.mkdir(parents=True)
    stamp = target / "my-agent-release.json"
    stamp.write_text("{}")
    os.utime(stamp, ns=(1_000_000_000, 1_000_000_000))
    return fence.RuntimeLayout(target, target.parent, shared_python=tmp_path / "shared/bin/python3.14t",
                               known=(target.parent / "runtime-before",))


def _no_echo(sentinels, *items):
    leaked = any(secret in repr(item) for secret in sentinels for item in items)
    assert not leaked


@pytest.mark.parametrize("case", [
    "zero", "one", "padding", "many", "script", "option", "truncated", "no_nul", "negative",
    "short", "overflow", "failed_fill", "hidden_name", "relative", "current", "exec", "foreign",
    "mixed", "ambiguous", "doubled", "doubled_elsewhere", "empty", "no_padding", "unrelated_suffix",
])
def test_darwin_bounds_and_erasure(layout, case, caplog):
    caplog.set_level(logging.DEBUG)
    arg_secret, env_secret = secrets.token_hex(12), secrets.token_hex(12)
    old = layout.known[0]
    before = os.fsencode(old / "bin/python3")
    target = os.fsencode(layout.target / "bin/python3")
    shared = os.fsencode(layout.shared_python)
    current = os.fsencode(layout.local_root / "current/bin/python")
    outside = os.fsencode(layout.local_root.parent / "venv/bin/python3")
    hidden = os.fsencode(layout.local_root / ("runtime-" + arg_secret) / "bin/python")
    expect = Evidence("old_runtime", Path(old.name), "argv_path")
    argv = [before]
    exe = shared
    if case == "zero":
        argv = []
        expect = Evidence()
    elif case == "many":
        argv = [target, b"-X", b"gil=0", before, *([arg_secret.encode()] * 99)]
        expect = Evidence("target", Path(layout.target.name), "argv_path")
    elif case == "script":
        argv = [shared, before]
    elif case == "option":
        argv = [shared, b"-" + before, before]
        expect = Evidence()
    elif case == "hidden_name":
        argv = [hidden]
        expect = Evidence("old_runtime", None, "argv_path")
    elif case == "relative":
        argv = [b"python", b"runtime-before/bin/my-agent"]
        expect = Evidence()
    elif case == "current":
        argv = [current, b"-c"]
        expect = Evidence("target", Path(layout.target.name), "argv_path")
    elif case == "exec":
        argv, exe = [shared], before
        expect = Evidence("old_runtime", Path(old.name), "exec_path")
    elif case == "foreign":
        argv = [outside, b"-c", target]
        expect = Evidence("foreign_python")
    elif case == "mixed":
        argv, exe = [target], before
        expect = Evidence("old_runtime", Path(old.name), "exec_path")
    elif case == "ambiguous":
        argv = [os.fsencode(layout.target / "../runtime-before/bin/python3")]
    elif case == "doubled":
        # 脚本拼出来的双斜杠：目录仍然认得出来。
        argv = [os.fsencode(f"/{layout.target}//./bin/python3")]
        expect = Evidence("target", Path(layout.target.name), "argv_path")
    elif case == "doubled_elsewhere":
        argv = [shared, os.fsencode(f"{layout.local_root}/data//job/../service.py")]
        expect = Evidence()
    elif case == "unrelated_suffix":
        argv = [os.fsencode(str(layout.local_root) + "-copy/runtime-before/bin/python3")]
        expect = Evidence("foreign_python")
    argc = {"truncated": 5, "negative": -1}.get(case, len(argv))
    raw = struct.pack("=i", argc) + exe + b"\0" * (1 if case == "no_padding" else 23)
    raw += b"".join(arg + b"\0" for arg in argv)
    if case == "no_nul":
        raw = raw[:-1]
    elif case == "truncated":
        raw += b"partial"
    else:
        # 即使尾部恰好像旧版启动路径，也不能参与判断。
        raw += before + b"\0ENV=" + env_secret.encode() + b"\0"
    buffer = bytearray(raw + b"unused-" + env_secret.encode())

    def fill(data):
        if case == "failed_fill":
            raise OSError(env_secret)
        return {"empty": 0, "overflow": len(data) + 1, "short": 2}.get(case, len(raw))

    try:
        evidence = consume_arguments(layout, buffer, fill, darwin=True)
    except (ValueError, OSError) as error:
        _no_echo((arg_secret, env_secret), error, caplog.text)
        assert str(error) in {"inventory_gap", "visibility_unknown"}
        assert error.__context__ is None
        assert case in {"negative", "short", "empty", "truncated", "no_nul", "overflow", "failed_fill"}
    else:
        _no_echo((arg_secret, env_secret), evidence, caplog.text)
        assert case not in {"negative", "short", "empty", "truncated", "no_nul", "overflow", "failed_fill"}
        assert evidence == expect
    finally:
        empty = not any(buffer)
        assert empty


class _Child:
    pid = 41
    returncode = None


@pytest.mark.parametrize("case,status", [
    ("old", "old_runtime_alive"), ("target", "ready"), ("old_script", "old_runtime_alive"),
    ("foreign", "ready"), ("current", "ready"), ("retarget", "old_runtime_alive"),
    ("bare", "unattributed"), ("missing", "visibility_unknown"), ("malformed", "inventory_gap"),
    ("no_authority", "unattributed"), ("pid_changed", "identity_changed"), ("parent_changed", "identity_changed"),
    ("uid_changed", "visibility_unknown"), ("other_exe", "ready"), ("reused", "identity_changed"),
    ("dead", "identity_changed"), ("inventory", "old_runtime_alive"), ("other_after", "identity_changed"),
])
def test_synthetic_linux_exact_child_scope(layout, tmp_path, monkeypatch, case, status, caplog):
    caplog.set_level(logging.DEBUG)
    arg_secret, env_secret = secrets.token_hex(12), secrets.token_hex(12)
    proc = tmp_path / "fake-proc"
    entry = proc / "41"
    entry.mkdir(parents=True)
    old = layout.known[0] / "bin/python"
    current = layout.local_root / "current/bin/python"
    shared = layout.shared_python
    target = layout.target / "bin/python"
    foreign = tmp_path / "dev/bin/python"
    commands = {"old": [old], "target": [target], "old_script": [shared, old], "foreign": [foreign],
                "current": [current], "retarget": [current]}
    exe = entry / "exe"
    exe.symlink_to(foreign if case == "other_exe" else shared)
    command = commands.get(case, [shared])
    raw = b"".join(os.fsencode(p) + b"\0" for p in command)
    raw += b"-c\0" + os.fsencode(old) + b"\0" + arg_secret.encode() + b"\0"
    if case != "missing":
        (entry / "cmdline").write_bytes(b"truncated" if case == "malformed" else raw)
    (entry / "environ").write_bytes(env_secret.encode())
    (entry / "maps").write_bytes(b"1000-2000 r-xp 0000 08:01 1    [heap]\n")
    parent = 0 if case == "parent_changed" else os.getpid()
    stat = entry / "stat"

    def birth(ticks):
        stat.write_text(f"41 (multi ) name) S {parent} " + "0 " * 17 + str(ticks) + " 0\n")

    birth(111 if case == "pid_changed" else 101)
    if case == "retarget":
        stamp = layout.target / "my-agent-release.json"
        os.utime(stamp, ns=(2_000_000_000, 2_000_000_000))
    monkeypatch.setattr(fence, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(fence, "time", SimpleNamespace(
        time_ns=lambda: 0, clock_gettime_ns=lambda _: 0, CLOCK_BOOTTIME=1))
    monkeypatch.setattr(fence, "Popen", _Child)
    child = _Child()
    controlled = {} if case == "no_authority" else {41: child}
    source = fence.NativeInventory({41: 101}, controlled_children=controlled)
    source._proc = proc
    source._ticks = 100
    if case == "dead":
        child.returncode = 0
    elif case == "uid_changed":
        source.uid += 1
    opened = []
    original = Path.open

    def record(path, *args, **kwargs):
        if path.parent == entry:
            opened.append(path.name)
            if path.name == "cmdline" and case == "reused":
                birth(102)
            if path.name == "cmdline" and case == "other_after":
                exe.unlink()
                exe.symlink_to(foreign)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", record)

    def launch(pid, start):
        assert pid == 41 and start == 1_010_000_000
        assert case in {"inventory", "bare", "no_authority"}
        return (old,) if case == "inventory" else None

    def scan():
        return fence.discover_runtime_processes(layout, launch_paths=launch, inventory_factory=lambda: source)

    result = fence.wait_for_storage_fence(scan, timeout=0)
    _no_echo((arg_secret, env_secret, str(tmp_path)), result, source, result.next_action, caplog.text)
    assert result.status == status
    assert "environ" not in opened
    skipped = {"no_authority", "pid_changed", "parent_changed", "uid_changed", "other_exe", "dead"}
    assert opened.count("cmdline") == (0 if case in skipped else 1)
    assert ("maps" in opened) == (case in {"inventory", "bare", "no_authority"})
    if case == "foreign":
        assert result.foreign_python == ((41, 1_010_000_000),)
        assert result.foreign_pids == (41,) and result.foreign_count == 1
        assert "not an installed runtime; ignored" in result.next_action
    elif status == "unattributed":
        assert result.unattributed == ((41, 1_010_000_000),)
    elif status == "old_runtime_alive":
        assert result.old[0].reason == {"retarget": "started_before_release",
                                       "inventory": "inventory"}.get(case, "argv_path")
    elif case in {"target", "current"}:
        assert result.targets[0].reason == "argv_path"
    else:
        assert not result.targets and not result.old


@pytest.mark.parametrize("scope", [{}, {41: None}, {41: 101}])
def test_no_pid_only_argument_authority(scope):
    with pytest.raises(ValueError, match="inventory_gap"):
        fence.NativeInventory(scope, controlled_children={41: _Child()})
