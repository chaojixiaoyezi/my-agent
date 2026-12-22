"""Synthetic process inventories plus only a private, cooperative child."""

from __future__ import annotations

import os
import select
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.common.process_identity import process_birth
from agent_py_agent.agent.common.runtime_process_discovery import (
    FenceResult,
    NativeInventory,
    RuntimeLayout,
    classify_runtime_process,
    discover_runtime_processes,
    wait_for_storage_fence,
)


@pytest.fixture
def layout(tmp_path):
    target = tmp_path / "runtime-new"
    target.mkdir()
    (target / "my-agent-release.json").write_text("{}")
    releases = tmp_path / "install/releases"
    return RuntimeLayout(target, tmp_path, releases, Path("/opt/shared/bin/python"),
                         (tmp_path / "runtime-older", tmp_path / "runtime-before", releases / "v1"))


class _Fixture:
    def __init__(self, executable, starts):
        self.path = executable
        self.starts = iter(starts)

    def pids(self):
        return [17]

    def start_ns(self, pid):
        assert pid == 17
        return next(self.starts)

    def executable(self, pid):
        assert pid == 17
        return self.path


@pytest.mark.parametrize("example", ["exe", "interpreter", "script", "module", "overwritten", "target", "unrelated"])
def test_only_full_launch_paths_and_release_birth_matter(layout, example):
    path = layout.local_root / "runtime-older"
    new = layout.target / "bin/python"
    shared = Path("/opt/shared/bin/python")
    exe, launch = {
        "exe": (path / "bin/python", None),
        "interpreter": (shared, (path / "bin/python3",)),
        "script": (shared, (new, path / "bin/my-agent")),
        "module": (shared, (layout.releases / "v1/lib/agent_py_agent/__main__.py",)),
        "overwritten": (shared, (new,)),
        "target": (shared, (new,)),
        "unrelated": (Path("/opt/other/runtime-older/bin/editor"), None),
    }[example]
    start = layout.stamp()[2] + (-1 if example == "overwritten" else 1)
    item = classify_runtime_process(layout, layout.stamp()[2], 17, start, exe, launch)
    result = discover_runtime_processes(layout, launch_paths=lambda pid, stamp: launch,
                                        inventory_factory=lambda: _Fixture(exe, [start, start]))
    if example in {"target", "unrelated"}:
        assert item.kind == example and result.status == "ready" and not result.old
    else:
        assert result.status == "old_runtime_alive" and result.old == (item,)
        assert item.kind == "old_runtime" and item.pid == 17 and item.start_ns == start
        assert item.reason == {"overwritten": "started_before_release", "exe": "exec_path"}.get(example, "inventory")
        expected = layout.target if example == "overwritten" else layout.releases / "v1" if example == "module" else path
        assert item.runtime_path == Path(expected.name)


@pytest.mark.parametrize("scenario,code", [
    ("reused", "identity_changed"), ("permission", "visibility_unknown"), ("partial", "inventory_gap"),
    ("shared", "unattributed"), ("stamp", "visibility_unknown"), ("changed", "inventory_gap"),
])
def test_inconclusive_never_yields_ready(layout, scenario, code):
    def source():
        if scenario == "permission":
            raise PermissionError
        facts = _Fixture(layout.shared_python, [1, 2 if scenario == "reused" else 1])
        if scenario == "partial":
            facts.pids = lambda: []
        if scenario == "changed":
            os.utime(layout.target / "my-agent-release.json", ns=(2, 2))
        return facts

    if scenario == "stamp":
        layout = RuntimeLayout(layout.local_root / "runtime-missing", layout.local_root)
    result = wait_for_storage_fence(lambda: discover_runtime_processes(layout, inventory_factory=source))
    assert result.status == code and result.retry_at is not None and "旧布局" in result.next_action


def test_deploy_wait_bound_and_maintenance_recheck_have_no_background_work(layout, caplog):
    now, calls = [], []
    alive = discover_runtime_processes(layout, inventory_factory=lambda: _Fixture(layout.target / "bin/python", [1, 1]))

    def scan():
        calls.append(sum(now))
        return alive if sum(now) < 150 else FenceResult("ready")

    def check(previous=None):
        return wait_for_storage_fence(scan, previous=previous, clock=lambda: sum(now), sleep=now.append)

    first = check()
    assert first.status == "old_runtime_alive" and sum(now) == 30 and first.retry_at == 90
    count = len(calls)
    assert check(first) is first and len(calls) == count
    now.append(60)
    second = check(first)
    assert len(calls) == count + 1 and second.retry_at == 150
    now.append(60)
    assert check(second).status == "ready"
    assert caplog.text.count("STORAGE_FENCE_OLD_RUNTIME_ALIVE pid=17") == 1
    assert f"path={layout.target.name} reason=started_before_release" in caplog.text
    assert str(layout.local_root) not in caplog.text


@contextmanager
def _cooperative_child(executable):
    # Only a temporary venv-style link, no wheel, config loader or application startup.
    executable.parent.mkdir(parents=True)
    executable.symlink_to(sys.executable)
    env = {"HOME": str(executable.parent), "PYTHONDONTWRITEBYTECODE": "1"}
    child = subprocess.Popen([str(executable), "-c", "import sys; print('ok', flush=True); sys.stdin.read(1)"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
    try:
        assert select.select([child.stdout], [], [], 10)[0]
        assert child.stdout.readline() == b"ok\n"
        yield child.pid
    finally:
        child.stdin.close()
        child.stdout.close()
        assert child.wait(timeout=15) == 0


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="native birth available on macOS and Linux")
@pytest.mark.parametrize("same_prefix", [False, True])
def test_only_this_child_is_examined_until_it_exits(layout, same_prefix):
    layout = replace(layout, shared_python=Path(sys.executable).resolve(strict=True))
    prefix = layout.target if same_prefix else layout.local_root / "runtime-before"
    exe = prefix / "bin/python"
    with _cooperative_child(exe) as owned:
        source = NativeInventory({owned: process_birth(owned)})
        start = source.start_ns(owned)
        if same_prefix:
            stamp = layout.target / "my-agent-release.json"
            future = start + 1_000_000_000
            os.utime(stamp, ns=(future, future))

        def launch(pid, birth):
            assert pid == owned and birth == start
            return (exe,)

        def scan():
            return discover_runtime_processes(layout, launch_paths=launch, inventory_factory=lambda: source)

        blocked = wait_for_storage_fence(scan, timeout=0)
        assert blocked.status == "old_runtime_alive"
        assert blocked.old[0].reason == ("started_before_release" if same_prefix else "inventory")
    # Only the synthetic deployment process remains. Do not re-open the departed PID.
    def remaining():
        return _Fixture(layout.target / "bin/python", [layout.stamp()[2] + 1] * 2)

    assert wait_for_storage_fence(lambda: discover_runtime_processes(layout, inventory_factory=remaining),
                                  previous=blocked, clock=lambda: blocked.retry_at).status == "ready"


def test_thousand_synthetic_processes(layout):
    class Inventory:
        def pids(self):
            return range(1, 1001)

        def start_ns(self, pid):
            return 1

        def executable(self, pid):
            return layout.local_root / "runtime-old/bin/python"

    start = time.thread_time()
    result = discover_runtime_processes(layout, inventory_factory=Inventory)
    elapsed = time.thread_time() - start  # 只算本线程的 CPU，排队等核不算
    assert len(result.old) == 1000
    assert elapsed < 0.2
