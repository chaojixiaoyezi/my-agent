"""只在临时目录模拟 Linux 枚举期间正常退出的进程，不盘点宿主。"""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import runtime_process_discovery as fence
from agent_py_agent.agent.common.runtime_launch_paths import Evidence


@pytest.mark.parametrize("error", [FileNotFoundError, ProcessLookupError, PermissionError])
def test_linux_entry_stat_during_enumeration(tmp_path, monkeypatch, error):
    proc = tmp_path / "synthetic-proc"
    proc.mkdir()
    target = tmp_path / "runtime-new"
    target.mkdir()
    stamp = target / "my-agent-release.json"
    stamp.write_text("{}")
    os.utime(stamp, ns=(1_000_000_000, 1_000_000_000))
    layout = fence.RuntimeLayout(target, tmp_path)
    image = fence.PublishedImage(150, Evidence("target", Path(target.name), "exec_path"))
    images = {11: image, 13: image}
    for pid in images:
        entry = proc / str(pid)
        entry.mkdir()
        (entry / "stat").write_text(f"{pid} (worker) S " + "0 " * 18 + "150 0\n")

    transient = proc / "12"

    def entry_stat(*, follow_symlinks):
        assert follow_symlinks is False
        if error is not PermissionError:
            transient.rmdir()
        raise error

    @contextmanager
    def scan(root):
        assert root == proc
        transient.mkdir(exist_ok=True)
        with os.scandir(root) as rows:
            # 固定顺序，验证消失条目前后的成员都保留。
            yield (
                SimpleNamespace(name=row.name, stat=entry_stat) if row.name == "12" else row
                for row in sorted(rows, key=lambda item: item.name)
            )

    monkeypatch.setattr(fence, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(fence, "time", SimpleNamespace(
        time_ns=lambda: 0, clock_gettime_ns=lambda _: 0, CLOCK_BOOTTIME=1))
    monkeypatch.setattr(fence, "_LINUX_ANCHOR", None)
    monkeypatch.setattr(fence, "os", SimpleNamespace(
        getpid=lambda: 11, geteuid=lambda: proc.stat().st_uid, scandir=scan, sysconf=lambda _: 100))
    monkeypatch.setattr(fence._BirthInventory, "_proc", proc)
    source = fence._BirthInventory({pid: record.birth for pid, record in images.items()})
    if error is PermissionError:
        with pytest.raises(PermissionError):
            source.pids()
        assert fence.discover_runtime_processes(layout, published_images=images).status == "visibility_unknown"
        return

    assert list(source.pids()) == [11, 13]
    result = fence.discover_runtime_processes(layout, published_images=images)
    assert result.status == "ready"
    assert [item.pid for item in result.targets] == [11, 13]
