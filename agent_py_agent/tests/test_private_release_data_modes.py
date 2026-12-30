"""临时安装、合成权限与模拟时钟。不会启动服务或调用宿主机的服务管理器。"""
import json
import os
import stat
import subprocess
import sys
import time
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.user_space import core_state as core
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.cli import gateway_service
from agent_py_agent.tests import test_storage_wiring as wiring
from agent_py_agent.tests.test_core_state import _doc, _fixtures, _hour, _path
from agent_py_agent.tests.test_private_release import _bundle
from agent_py_agent.tests.test_storage_activation_repass import ctx as ctx
from scripts.private_release import installer

DENIED = "OWNER_STATE_PERMISSION_DENIED"


def mode(path):
    return stat.S_IMODE(path.lstat().st_mode)


def test_installed_launcher_uses_private_creation_mask(tmp_path, monkeypatch):
    # 随临时包校验并安装一个不读参数、只创建两个样件的解释器替身。
    source = tmp_path / "bundle"
    child = source / "runtime/bin/python3"
    child.parent.mkdir(parents=True)
    child.write_text('#!/bin/sh\nmkdir "$MY_AGENT_HOME/sample-dir"\n: > "$MY_AGENT_HOME/sample-file"\n')
    child.chmod(0o755)
    prefix = tmp_path / "install"
    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    installer.install(_bundle(source), prefix)
    launcher = prefix / "bin/my-agent"
    subprocess.run([str(launcher)], umask=0o002, check=True, timeout=10)
    assert (mode(prefix / "data/sample-file"), mode(prefix / "data/sample-dir")) == (0o600, 0o700)
    assert "set -euo pipefail\numask 077\n" in launcher.read_text()


def test_direct_python_gateway_unit_sets_private_creation_mask():
    unit = gateway_service._format_systemd_unit_section("/tmp/python -m agent_py_agent", "/tmp/test", "/bin")
    assert "UMask=0077" in unit.splitlines()


@pytest.fixture
def old_install(tmp_path, monkeypatch):
    prefix = tmp_path / "synthetic install's"
    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    installer.install(_bundle(tmp_path / "before"), prefix)
    update = _bundle(tmp_path / "after", "test.2")
    monkeypatch.setattr(installer, "__file__", str(update / "installer.py"))
    monkeypatch.setattr(sys, "argv", ["installer", "--update", "--prefix", str(prefix)])
    monkeypatch.setattr(installer, "skill_link_preflight", lambda _: [])
    monkeypatch.setattr(installer, "_supervisor_unit_release", lambda *_: None)
    monkeypatch.setattr(installer, "_linux_bwrap_preflight", lambda _: None)
    # 服务边界完全由夹具接管，保留停止后的真实安装、持久树和 current 发表路径。
    monkeypatch.setattr(installer, "update_services", lambda *_a, **_kw: (False, False, "all"))
    return prefix


@pytest.mark.parametrize("suffix,entries,old_list", [
    ("py", 1_000, "legacy"), ("pyc", 10_000, "missing"), ("py", 1_000, "malformed"), ("pyc", 1_000, "unreadable"),
    ("pyc", 1_000, "linked"),
])
def test_update_walk_depends_on_replaced_release(old_install, tmp_path, monkeypatch, capsys, suffix, entries, old_list):
    from agent_py_agent.agent.common import offline_data_modes

    prefix = old_install
    previous = prefix / "current/release.json"
    manifest = json.loads(previous.read_bytes())
    if old_list == "missing":
        del manifest["files"]
    elif old_list == "malformed":
        manifest["files"] = ["agent_py_agent/agent/common/offline_data_modes.py"]
    previous.write_text("{" if old_list == "unreadable" else json.dumps(manifest))
    source = tmp_path / "with-modes"
    module = source / f"runtime/lib/python3.14/site-packages/agent_py_agent/agent/common/offline_data_modes.{suffix}"
    module.parent.mkdir(parents=True)
    module.touch()
    bundle = _bundle(source, "with-modes")
    monkeypatch.setattr(installer, "__file__", str(bundle / "installer.py"))
    history = prefix / "data/history"
    history.mkdir()
    for index in range(entries):
        (history / str(index)).touch()
    sample = history / "0"
    sample.chmod(0o664)
    walk = Mock(wraps=offline_data_modes.tighten_offline_data_modes)
    monkeypatch.setattr(offline_data_modes, "tighten_offline_data_modes", walk)
    message = "旧数据的权限上一版已收紧，这次不用再走全部文件"
    assert installer.main() == 0
    assert walk.call_count == 1 and mode(sample) == 0o644 and message not in capsys.readouterr().out
    walk.reset_mock()
    if old_list == "linked":
        data = prefix / "data"
        data.symlink_to(data.rename(tmp_path / "mounted-data"))
    monkeypatch.setattr(installer, "__file__", str(tmp_path / "after/installer.py"))
    replace = os.replace

    def interrupt(src, dst, **kwargs):
        if dst == prefix / "current":
            raise KeyboardInterrupt
        return replace(src, dst, **kwargs)

    with monkeypatch.context() as stopped:
        stopped.setattr(os, "replace", interrupt)
        with pytest.raises(KeyboardInterrupt):
            installer.main()
    assert (prefix / "current").resolve().name == "with-modes"
    assert walk.call_count == 0 and message in capsys.readouterr().out
    assert installer.main() == 0
    assert walk.call_count == 0
    assert capsys.readouterr().out.splitlines().count(message) == 1


def test_update_repairs_only_eligible_entries_each_time(old_install, monkeypatch, capsys):
    p = old_install
    data = p / "data"
    folder = data / "storage-migration"
    folder.mkdir()
    sources = (data / "maintenance.json", folder / "manifest.json", folder / "checkpoint.json")
    paths = (*sources, folder, data)
    for index, path in enumerate(sources):
        path.write_bytes(bytes([index]))
    for path, bits in zip(paths, (0o664, 0o666, 0o664, 0o775, 0o775)):
        path.chmod(bits)
    outside = p / "outside"
    outside.write_bytes(b"outside")
    outside.chmod(0o600)
    (data / "outside-link").symlink_to(outside)
    extra = p / "releases/keep"
    extra.write_bytes(b"keep")
    extra.chmod(0o664)
    multi = data / "multi"
    multi.write_bytes(b"multi")
    multi.chmod(0o664)
    os.link(multi, data / "multi-again")
    seen = []

    def services(prefix, *, restore=None):
        assert prefix == p
        seen.append((restore is not None, mode(sources[0])))
        return (False, False, "all")

    monkeypatch.setattr(installer, "update_services", services)
    for changed in (5, 0, 1):
        if changed == 1:
            sources[0].chmod(0o664)  # 回滚后的同版再更新也须收紧。
        assert installer.main() == 0
        assert f"已收紧 {changed} 个同组/他人可写的数据文件和文件夹（未改内容）；跳过 3 个" in capsys.readouterr().out
        assert tuple(map(mode, paths)) == (0o644, 0o644, 0o644, 0o755, 0o755)
        assert tuple(path.read_bytes() for path in sources) == (b"\0", b"\1", b"\2")
        assert mode(multi) == mode(data / "multi-again") == 0o664
        assert (data / "outside-link").is_symlink() and mode(outside) == 0o600
        assert mode(extra) == 0o664 and extra.read_bytes() == b"keep"
    assert seen == [(False, 0o664), (True, 0o644), (False, 0o644), (True, 0o644),
                    (False, 0o664), (True, 0o644)]


@pytest.mark.parametrize("stopped", [True, False], ids=["stop-failed", "still-active"])
def test_unconfirmed_stop_never_changes_modes(old_install, monkeypatch, stopped):
    path = old_install / "data/sample"
    path.touch()
    path.chmod(0o664)
    if stopped:
        def refuse(*_, **__):
            raise ValueError("stop not confirmed")
        monkeypatch.setattr(installer, "update_services", refuse)
    else:
        monkeypatch.setattr(installer, "assert_interactive_processes_exited", lambda _: None)
        monkeypatch.setattr(installer, "active_processes", lambda _: [123])
        monkeypatch.setattr(installer, "_settle_update_background", lambda _: ([123], None))
        monkeypatch.setattr(installer, "_busy_installation_error", lambda *_: ValueError("still active"))
    assert installer.main() == 1 and mode(path) == 0o664
    assert (old_install / "current").resolve().name == "test.1"


@pytest.mark.parametrize("owner", [wiring.LOCAL, wiring.USER])
def test_core_payloads_switch_after_update(old_install, owner):
    root = old_install / "data/owners" / owner
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    runtime = root / "runtime.db"
    ensure_private_sqlite_birth(runtime)
    RuntimeRepository(runtime)
    payloads = _fixtures(_hour())
    for domain, document in zip(core.DOMAINS, payloads):
        source = _path(root, domain)
        source.parent.mkdir(parents=True, exist_ok=True)
        write_private_json_file_atomic(source, document)
        source.chmod(0o664)
    # 与常见旧登录掩码一致：旧库和户根也可带组写；原接管协议不因收紧而被跳过。
    runtime.chmod(0o664)
    root.chmod(0o775)
    assert installer.main() == 0
    assert mode(runtime) == 0o644 and mode(root) == 0o755
    assert raise_storage_generation(runtime)
    for domain, expected in zip(core.DOMAINS, payloads):
        assert state.activate(root, domain, ready=True).state == "imported"
        assert state.domain_moved(root, domain) and _doc(root, domain) == expected


def schedule(ctx, owner):
    with control.snapshot(ctx.home) as db:
        return db.execute("SELECT due,delay FROM owner_rechecks WHERE owner=?", (owner,)).fetchone()


@pytest.mark.parametrize("owner", [wiring.LOCAL, wiring.USER])
@pytest.mark.parametrize("fixed", [False, True])
def test_permission_retry_on_first_tick_only(ctx, owner, fixed):
    path = _path(ctx.home / "owners" / owner, core.MAINTENANCE)
    path.chmod(0o664)
    wiring.finish(ctx)
    original = schedule(ctx, owner)
    assert original == (ctx.now + 3600, 3600)
    if fixed:
        path.chmod(0o644)
    ctx.now += 10
    ctx.runner = activation.Activation(ctx.home)
    ctx.runner.tick()
    assert schedule(ctx, owner) == (None if fixed else (ctx.now + 7200, 7200))
    domain = control.status(ctx.home, owner=owner)["domains"][core.MAINTENANCE.name]
    assert domain["reason"] == ("ready" if fixed else DENIED)
    if not fixed:
        for _ in range(4):
            ctx.runner.tick()
        assert schedule(ctx, owner) == (ctx.now + 7200, 7200)
        assert mode(path) == 0o664


@pytest.mark.parametrize("owner", [wiring.LOCAL, wiring.USER])
def test_permission_status_omits_data_dir_and_keeps_current_schedule(ctx, owner):
    root = ctx.home / "owners" / owner
    _path(root, core.MAINTENANCE).chmod(0o664)
    wiring.finish(ctx)
    due, _ = schedule(ctx, owner)
    eta = time.strftime("下次自动复查约 %H:%M", time.localtime(due))
    data = control.status(ctx.home, owner=owner)
    message = data["domains"][core.MAINTENANCE.name]["message"]
    assert all(s in message for s in ("同组", "他人", "归属", "维护", "暂停", "管理员", "核查", eta))
    assert all(s not in message for s in (str(ctx.home), "chmod", "无需操作", "update --package"))
    if owner == wiring.LOCAL:
        with control.ledger(ctx.home) as db, db:
            progress = control.read(db, "progress")
            control.write(db, "progress", {**progress, "reason": "main_required"})
        main = control.status(ctx.home)["message"]
        assert "主用户" in main and eta in main and "无需操作" not in main


@pytest.mark.parametrize("owner", [wiring.LOCAL, wiring.USER])
def test_restart_preserves_other_refusal_deadline(ctx, owner):
    _path(ctx.home / "owners" / owner, core.CURSOR).write_bytes(b"{")
    wiring.finish(ctx)
    before = schedule(ctx, owner)
    assert before == (ctx.now + 3600, 3600)
    ctx.now += 10
    activation.Activation(ctx.home).tick()
    assert schedule(ctx, owner) == before


@pytest.mark.parametrize("difference", ["inode", "owner"])
def test_unconfirmed_open_handle_is_counted_without_fchmod(tmp_path, monkeypatch, difference):
    # 两份静态元数据不一致；不交换路径、不启动竞态写者。
    from agent_py_agent.agent.common import offline_data_modes

    prefix = tmp_path.resolve()
    data = prefix / "data"
    data.mkdir(mode=0o700)
    sample = data / "sample"
    sample.write_bytes(b"keep")
    sample.chmod(0o664)
    listed = sample.lstat()
    original = os.fstat

    def different(fd):
        info = original(fd)
        if not os.path.samestat(listed, info):
            return info
        fields = list(info)
        fields[stat.ST_INO if difference == "inode" else stat.ST_UID] += 1
        return os.stat_result(fields)

    monkeypatch.setattr(os, "fstat", different)
    assert offline_data_modes.tighten_offline_data_modes(prefix) == (0, 1)
    assert mode(sample) == 0o664 and sample.read_bytes() == b"keep"


def test_fd_path_unavailable_revalidates_from_prefix(tmp_path, monkeypatch):
    from agent_py_agent.agent.common import offline_data_modes

    prefix = tmp_path.resolve()
    data = prefix / "data"
    data.mkdir(mode=0o700)
    sample = data / "sample"
    sample.touch()
    sample.chmod(0o664)
    monkeypatch.setattr(offline_data_modes, "directory_real_path", lambda _: None)
    assert offline_data_modes.tighten_offline_data_modes(prefix) == (1, 0)
    assert mode(sample) == 0o644


def test_wait_flag_alone_is_not_a_stopped_update(old_install, tmp_path):
    sample = old_install / "data/sample"
    sample.touch()
    sample.chmod(0o664)
    installer.install(_bundle(tmp_path / "direct", "direct"), old_install, settle_background_on_update=True)
    assert mode(sample) == 0o664


def test_permission_status_on_older_ledger_has_no_invented_deadline(ctx):
    _path(ctx.local, core.MAINTENANCE).chmod(0o664)
    wiring.finish(ctx)
    with control.ledger(ctx.home) as db, db:
        db.execute("DROP TABLE owner_rechecks")
    row = control.status(ctx.home)["domains"][core.MAINTENANCE.name]
    assert row["reason"] == DENIED and "暂停" in row["message"] and "下次自动复查约" not in row["message"]


def test_first_tick_uses_one_cutoff_when_wall_clock_advances(ctx, monkeypatch):
    # 飞书阻断时主户已通过，发现轮已结束；只有同一拍的到期队列能在本拍复核该户。
    path = _path(ctx.user, core.MAINTENANCE)
    path.chmod(0o664)
    wiring.finish(ctx)
    assert schedule(ctx, wiring.USER) == (ctx.now + 3600, 3600)
    path.chmod(0o644)

    def clock():
        ctx.now += 0.001
        return ctx.now

    monkeypatch.setattr(activation.time, "time", clock)
    activation.Activation(ctx.home).tick()
    assert schedule(ctx, wiring.USER) is None
    assert control.status(ctx.home, owner=wiring.USER)["domains"][core.MAINTENANCE.name]["reason"] == "ready"


def test_status_never_exposes_installation_paths_or_shells(tmp_path):
    from pathlib import Path

    for path in (tmp_path / "installer's data", Path("/"), Path.home()):
        message = control._permission_message(path, None)
        assert str(path) not in message and "find " not in message and "chmod" not in message
        assert "归属" in message and "核查" in message


def test_displaying_refusal_changes_neither_single_nor_linked_file(tmp_path):
    data = tmp_path / "private data"
    data.mkdir()
    one, held = data / "one", data / "held"
    for path in (one, held):
        path.write_bytes(b"sample")
        path.chmod(0o664)
    os.link(held, data / "held-again")
    message = control._permission_message(data, None)
    assert str(data) not in message and "chmod" not in message
    assert mode(one) == mode(held) == 0o664 and one.read_bytes() == b"sample"


def test_unapplied_mode_change_is_not_reported_as_success(tmp_path, monkeypatch):
    from agent_py_agent.agent.common import offline_data_modes

    prefix = tmp_path.resolve()
    data = prefix / "data"
    data.mkdir(mode=0o700)
    sample = data / "sample"
    sample.touch()
    sample.chmod(0o664)
    monkeypatch.setattr(os, "fchmod", lambda *_: None)
    with pytest.raises(ValueError, match="未收紧"):
        offline_data_modes.tighten_offline_data_modes(prefix)
    assert mode(sample) == 0o664
