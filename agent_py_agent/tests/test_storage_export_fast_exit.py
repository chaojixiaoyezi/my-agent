"""每例一个一次性子进程，仅在本例三户临时根内，完成指定 SQL 提交或摘件即自行终止。"""
from __future__ import annotations

KEPT_VIEW = False

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.tests import test_storage_export_recovery as recovery


def _crash(tmp_path, source):
    # 不收外部 PID 或数据库路径。子进程只在刚建好的当前测试目录下使用固定相对路径。
    assert tmp_path.stat().st_uid == os.geteuid()
    result = subprocess.run([sys.executable, "-X", "gil=0", "-c", source], cwd=tmp_path,
                            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])},
                            stdin=subprocess.DEVNULL, timeout=45)
    assert result.returncode == -signal.SIGKILL


def test_stopped_with_three_live_wal_pairs(tmp_path, monkeypatch, capsys):
    ctx = recovery._three(tmp_path, monkeypatch)
    recovery._advance(ctx, monkeypatch)
    paths = [control._path(ctx.home), ctx.subject / "runtime.db", ctx.subject / recovery._DB]
    _crash(tmp_path, """
import os, signal
from contextlib import ExitStack
from pathlib import Path
from agent_py_agent.tests.test_storage_export_recovery import _commit, _DB

home = Path.cwd() / "data"
subject = home / "owners/providers/feishu/users/second"
stack = ExitStack()
for path in (home / "system/storage-control.sqlite3", subject / "runtime.db", subject / _DB):
    _commit(path, stack)
os.kill(os.getpid(), signal.SIGKILL)
""")
    for path in paths:
        assert Path(str(path) + "-wal").stat().st_size > 32
        assert Path(str(path) + "-shm").stat().st_size
    recovery._check_recovery(ctx, monkeypatch, capsys, paths, "killed")


@pytest.mark.parametrize("missing", [False, True])
def test_rewrite_after_body_unlinked(tmp_path, monkeypatch, capsys, missing):
    ctx = recovery._three(tmp_path, monkeypatch)
    body = recovery._body(ctx.subject)
    _crash(tmp_path, """
import os, signal
from datetime import UTC, datetime, timedelta
from pathlib import Path
from agent_py_agent.agent.common import runtime_process_discovery as fence
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.tests.test_storage_export_recovery import _DB

base = Path.cwd()
home = base / "data"
subject = home / "owners/providers/feishu/users/second"
layout = fence.RuntimeLayout(base / "runtime-toy", base)
proc = fence.RuntimeProcess(os.getpid(), 123, Path("runtime-toy"), "target", "exec_path")
def discover(*a, **kw):
    return fence.FenceResult("ready", targets=(proc,))

activation.current_layout = lambda: layout
fence.discover_runtime_processes = bodies.discover_runtime_processes = discover
later = datetime.now(UTC) + timedelta(days=8)
retire = bodies.retire_owner_short_bodies
bodies.retire_owner_short_bodies = lambda root, store, *, now: retire(root, store, now=later)
publish, unlink = bodies._publish_pending, bodies._unlink
def checkpoint(page, pending):
    publish(page, pending)
    if page.store.db_path == subject / _DB:
        def finish(fd, name):
            assert name.endswith(".txt")
            unlink(fd, name)
            os.kill(os.getpid(), signal.SIGKILL)
        bodies._unlink = finish
bodies._publish_pending = checkpoint
runner = activation.Activation(home)
for _ in range(64):
    runner.tick()
""")
    assert not body.exists() and body.with_suffix(".txt.lock").is_file()
    recovery._check_rewrite(ctx, capsys, "new", resume=True, missing=missing)
