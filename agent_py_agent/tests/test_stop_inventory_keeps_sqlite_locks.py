"""停机清单在已经接待用户的网关里复核全部 owner；它不得动 SQLite 的文件，否则本进程的记录锁全部释放。

2026-12-22 线上：复核线程另开再关 runtime.db 与 -shm，锁没了，外部读者截短 -shm，网关读映射页时 SIGBUS。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import ExitStack, closing
from pathlib import Path

import pytest

from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
from agent_py_agent.agent.gateway_parts import standalone_runtime_inventory as runtime_inventory
from agent_py_agent.agent.gateway_parts import standalone_stop_writer as writer
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.tooling.process_session_store import process_session_store_root
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests._sqlite_lock_probe import sqlite_lock_holders
from agent_py_agent.tests.test_gateway_standalone_migration import stopped_home

# 这里看的是库文件旁边的 -wal 和 -shm；测试视图列目录时会开关一次库，把它们收掉。
KEPT_VIEW = False

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX record lock 的关闭语义")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """一次正常停机留下的数据根，本机与飞书各一个 owner。"""
    case = stopped_home(tmp_path, monkeypatch)
    feishu = resolve_owner_home(case.home, OwnerIdentity.provider_user("feishu", "ou_synthetic"))
    feishu.home_dir.mkdir(parents=True)
    RuntimeRepository(runtime_db_path(feishu.home_dir))
    process_session_store_root(feishu.home_dir, feishu.home_dir).mkdir(parents=True)
    case.databases = [runtime_db_path(owner.home_dir) for owner in (case.owner, feishu)]
    case.recorded_home = json.loads(case.old_raw)["standalone_stop"]["home"]
    return case


def test_live_locks_survive_the_recheck(home, monkeypatch):
    seen = []

    def observe():
        seen.append([sqlite_lock_holders(database) for database in home.databases])
        return ()

    # 两次完整清单之间的原观察点：此时每个 owner 已被准备读口和第一遍清单读过。
    monkeypatch.setattr(writer, "model_call_drain_snapshot", observe)
    with ExitStack() as live:
        for database in home.databases:
            live.enter_context(closing(sqlite3.connect(database))).execute("SELECT count(*) FROM tasks").fetchone()
        observe()
        sources = writer.recheck_stop_inventory(home.paths, home.config, home.recorded_home)
        observe()
    assert sources["runtime_owner_count"] == 2
    assert seen == [[{"main": os.getpid(), "shm": os.getpid()}] * 2] * 3


# 与线上同形：线程不停读写并开关连接，外部进程不停开关同一个库，复核线程反复跑全部 owner。
_SERVING_GATEWAY = r'''
import json, sqlite3, sys, threading, time
from argparse import Namespace
from contextlib import closing
from pathlib import Path
from agent_py_agent.agent.gateway_parts import standalone_inventory, standalone_stop_writer as writer
from agent_py_agent.cli import common

config_path, recorded_home, seconds, *databases = sys.argv[1:]
standalone_inventory._process_instance_terminated = lambda *_: True
args = Namespace(config=Path(config_path), workspace_root="")
paths, config = common.cold_gateway_paths(args), common.agent_configuration(args)[0]
stop, errors = threading.Event(), []

def serve(database, ready):
    try:
        with closing(sqlite3.connect(database, timeout=30)) as conversation:
            while not stop.is_set():
                with conversation:
                    conversation.execute("INSERT INTO load_probe VALUES (?)", ("x" * 400,))
                ready.set()
                with closing(sqlite3.connect(database, timeout=30)) as short:
                    short.execute("SELECT count(*) FROM load_probe").fetchone()
    except Exception as error:
        errors.append(repr(error))

threads = []
for database in databases * 2:
    ready = threading.Event()
    threads.append(threading.Thread(target=serve, args=(database, ready)))
    threads[-1].start()
    ready.wait(30)
print("serving", flush=True)
deadline, checks, refused = time.monotonic() + float(seconds), 0, 0
while time.monotonic() < deadline:
    refused += writer.recheck_stop_inventory(paths, config, recorded_home) is None
    checks += 1
print("checked", flush=True)
sys.stdin.readline()
stop.set()
for thread in threads:
    thread.join()
print(json.dumps({"checks": checks, "refused": refused, "errors": errors}), flush=True)
'''
_OUTSIDE_READER = r'''
import json, os, sqlite3, sys
from contextlib import closing
databases, errors, shrunk, reads = sys.argv[1:], [], 0, 0
sizes = dict.fromkeys(databases, 0)

def look(database):
    size = os.stat(database + "-shm").st_size
    shrunk = size < sizes[database]
    sizes[database] = size
    return shrunk

while not os.path.exists(databases[0] + ".done"):
    for database in databases:
        try:
            shrunk += look(database)
            with closing(sqlite3.connect(database, timeout=30)) as outside:
                outside.execute("SELECT count(*) FROM load_probe").fetchone()
                shrunk += look(database)
            shrunk += look(database)
        except (sqlite3.Error, OSError) as error:
            errors.append(repr(error))
        reads += 1
print(json.dumps({"reads": reads, "shrunk": shrunk, "errors": errors[:5]}))
'''


def test_serving_gateway_survives_the_recheck_next_to_an_outside_reader(home, tmp_path):
    databases = [str(database) for database in home.databases]
    for database in databases:
        with closing(sqlite3.connect(database)) as conn:
            conn.execute("CREATE TABLE load_probe(value)")
    pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}
    with ExitStack() as running:
        gateway = running.enter_context(subprocess.Popen(
            [sys.executable, "-c", _SERVING_GATEWAY, str(tmp_path / "agent.yaml"), home.recorded_home, "3", *databases],
            cwd=Path(writer.__file__).parents[3], **pipes))
        running.callback(gateway.kill)
        assert gateway.stdout.readline() == "serving\n"
        reader = running.enter_context(subprocess.Popen([sys.executable, "-I", "-c", _OUTSIDE_READER, *databases], **pipes))
        running.callback(reader.kill)
        checked = gateway.stdout.readline()
        # 先停外部读者，再让网关关掉最后的连接。
        Path(databases[0] + ".done").touch()
        outside, reader_trouble = reader.communicate(timeout=60)
        served, trouble = gateway.communicate("stop\n", timeout=60)
    assert (gateway.returncode, checked) == (0, "checked\n"), trouble[-2000:]
    served, outside = json.loads(served), json.loads(outside)
    assert served["errors"] == [] and outside["errors"] == [] and outside["shrunk"] == 0, (served, outside, reader_trouble)
    assert served["checks"] > served["refused"] and outside["reads"]


def _swap(path: Path) -> None:
    """同名换成内容相同的另一个文件。"""
    twin = path.with_name(path.name + ".twin")
    shutil.copyfile(path, twin)
    twin.chmod(0o600)
    os.replace(twin, path)


@pytest.fixture
def owner(tmp_path):
    root = resolve_owner_home(tmp_path / "home", OwnerIdentity.provider_user("feishu", "ou_synthetic"))
    root.home_dir.mkdir(parents=True)
    RuntimeRepository(runtime_db_path(root.home_dir))
    runtime_inventory.runtime_responsibility_snapshot(root, prepare_read_facilities=True)
    assert runtime_inventory.runtime_responsibility_snapshot(root)["digest"]
    return root


@pytest.mark.parametrize("damage, reason", [
    ("journal", "runtime_journal_requires_original_recovery"),
    ("garbage", "runtime_database_header_invalid"),
    ("empty", "runtime_database_header_invalid"),
    ("cold", "runtime_read_facilities_missing"),
    ("no-shm", "runtime_read_facilities_missing"),
    ("no-wal", "runtime_read_facilities_missing"),
    ("swapped", "runtime_source_changed"),
    ("shm-swapped", "runtime_read_facilities_changed"),
])
def test_refusal_reasons(owner, monkeypatch, damage, reason):
    database = runtime_db_path(owner.home_dir)
    wal, shm = Path(f"{database}-wal"), Path(f"{database}-shm")
    if damage == "journal":
        Path(f"{database}-journal").write_bytes(b"rollback")
    elif damage == "garbage":
        database.write_bytes(b"not a database, " * 256)
    elif damage == "empty":
        database.write_bytes(b"")
    elif damage in {"cold", "no-shm", "no-wal"}:
        for side in {"cold": (wal, shm), "no-shm": (shm,), "no-wal": (wal,)}[damage]:
            side.unlink()
    else:
        changed = {"swapped": database, "shm-swapped": shm}[damage]
        monkeypatch.setattr(runtime_inventory, "_validate_runtime_rows", lambda *_: _swap(changed))
    names = {path.name for path in owner.home_dir.iterdir()}
    with pytest.raises(runtime_inventory.StopInventoryBlocked) as refused:
        runtime_inventory.runtime_responsibility_snapshot(owner)
    assert refused.value.reason == reason
    assert {path.name for path in owner.home_dir.iterdir()} == names


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm"])
@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_links_are_refused(owner, tmp_path, suffix, link):
    path = Path(f"{runtime_db_path(owner.home_dir)}{suffix}")
    outside = tmp_path / "outside"
    if link == "symlink":
        path.rename(outside)
        path.symlink_to(outside)
    else:
        os.link(path, outside)
    with pytest.raises(NoFollowPathError):
        runtime_inventory.runtime_responsibility_snapshot(owner)
