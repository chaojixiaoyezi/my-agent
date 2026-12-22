"""PROD-4：离线更新的同版本回滚字节码、启动链接、Supervisor user unit 修复顺序与回滚、就绪诊断（全部假 systemd）。"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent_py_agent.tests.test_private_release import _bundle
from scripts.private_release import installer

_UNIT = "my-agent-gw-supervisor.service"
_BYTECODE_DIR = "runtime/lib/python3.14/site-packages/agent_py_agent/config/__pycache__"


@pytest.fixture
def installed(tmp_path, monkeypatch):
    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    bundle = _bundle(tmp_path / "bundle")
    prefix = tmp_path / "install"
    installer.install(bundle, prefix)
    return bundle, prefix.resolve()


@pytest.fixture
def fake_systemctl(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "user-home"))
    calls = []
    real_which, real_run = installer.shutil.which, installer.subprocess.run
    monkeypatch.setattr(installer.shutil, "which", lambda name: "/usr/bin/systemctl" if name == "systemctl"
                        else real_which(name))

    def run(command, **kwargs):
        if command[0] == "systemctl":
            calls.append(command[1:])
            return subprocess.CompletedProcess(command, 0)
        return real_run(command, **kwargs)

    monkeypatch.setattr(installer.subprocess, "run", run)
    return calls


def _unit_dir(tmp_path):
    path = tmp_path / "user-home/.config/systemd/user"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _unit_text(exec_start):
    return f"[Unit]\nDescription=My-Agent Gateway Supervisor\n\n[Service]\nType=simple\n{exec_start}\nRestart=always\n"


def test_same_version_reinstall_prunes_only_runtime_bytecode(installed):
    bundle, prefix = installed
    release = prefix / "releases/test.1"
    planted = [f"{_BYTECODE_DIR}/agent_config.cpython-314.pyc", f"{_BYTECODE_DIR}/other.cpython-314t.pyc",
               "__pycache__/top.cpython-314.pyc"]
    for relative in planted:
        (release / relative).parent.mkdir(parents=True, exist_ok=True)
        (release / relative).write_bytes(b"runtime bytecode")
    installer.install(bundle, prefix)
    assert not any((release / relative).exists() for relative in planted)
    assert not (release / _BYTECODE_DIR).exists() and not (release / "__pycache__").exists()
    installer.verify(release)


@pytest.mark.parametrize("extra", ["extra.txt", "runtime/stray.pyc", f"{_BYTECODE_DIR}/notes.txt", "link"])
def test_bytecode_pruning_never_weakens_the_strict_verify(installed, extra):
    bundle, prefix = installed
    release = prefix / "releases/test.1"
    target = release / (f"{_BYTECODE_DIR}/linked.cpython-314.pyc" if extra == "link" else extra)
    target.parent.mkdir(parents=True, exist_ok=True)
    if extra == "link":
        target.symlink_to("../agent_config.yaml")
    else:
        target.write_bytes(b"x")
    with pytest.raises(ValueError, match="发行成员清单不完整或包含额外文件"):
        installer.install(bundle, prefix)
    assert target.is_symlink() or target.exists()


def test_reinstalling_the_same_version_puts_damaged_files_back(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    bundle = _bundle(tmp_path / "bundle")
    manifest = json.loads((bundle / "release.json").read_text())
    config, = manifest["files"]
    (bundle / "runtime/library.so").write_bytes(b"library")
    (bundle / "runtime/alias").symlink_to("library.so")
    manifest["files"].update({"runtime/library.so": {"sha256": hashlib.sha256(b"library").hexdigest()},
                              "runtime/alias": {"link": "library.so"}})
    (bundle / "release.json").write_text(json.dumps(manifest))
    prefix = tmp_path / "install"
    installer.install(bundle, prefix)
    release = prefix / "releases/test.1"
    (prefix / "data/keep.txt").write_bytes(b"user data")
    (release / "runtime/library.so").unlink()
    (release / "runtime/alias").unlink()
    (release / "runtime/alias").symlink_to("elsewhere")
    (release / config).write_bytes(b"damaged")
    capsys.readouterr()

    installer.install(bundle, prefix)
    installer.verify(release)
    assert "已从安装包补回 3 个文件" in capsys.readouterr().out
    assert (prefix / "data/keep.txt").read_bytes() == b"user data"
    installer.install(bundle, prefix)
    assert "补回" not in capsys.readouterr().out


@pytest.mark.parametrize("state", ["file", "stale_link", "dangling_link"])
def test_launcher_alias_is_repaired_to_the_stable_launcher(installed, state):
    bundle, prefix = installed
    alias = prefix / "bin/my-agent"
    alias.unlink()
    if state == "file":
        alias.write_text("#!/bin/sh\nexec old-release\n", encoding="utf-8")
    else:
        alias.symlink_to("../releases/test.1/release.json" if state == "stale_link" else "../releases/gone/bin")
    installer.install(bundle, prefix)
    assert alias.is_symlink() and installer.os.readlink(alias) == "my-agent-preview"


def test_stale_versioned_unit_is_repaired_reloaded_and_restorable(tmp_path, fake_systemctl):
    prefix = tmp_path / "install"
    config = prefix / "data/config/agent_config.yaml"
    unit = _unit_dir(tmp_path) / _UNIT
    stale = (f'ExecStart=:"{prefix}/releases/old.1/runtime/bin/python3" "-m" "agent_py_agent" "--config" '
             f'"{config}" "gateway" "supervisor"')
    original = _unit_text(stale).encode("utf-8")
    unit.write_bytes(original)
    plan = installer.plan_supervisor_unit_reconcile(prefix, _UNIT)
    assert unit.read_bytes() == original and fake_systemctl == []
    repaired = _unit_text(f'ExecStart=:"{prefix}/bin/my-agent" "--config" "{config}" "gateway" "supervisor"')
    assert plan["unit_after"] == repaired.encode("utf-8")
    installer.apply_supervisor_unit_reconcile(plan)
    assert unit.read_bytes() == repaired.encode("utf-8") and fake_systemctl == [["--user", "daemon-reload"]]
    installer.apply_supervisor_unit_reconcile(plan, restore=True)
    assert unit.read_bytes() == original and fake_systemctl[-1] == ["--user", "daemon-reload"]


def test_operator_override_is_preserved_and_production_shape_needs_no_change(tmp_path, fake_systemctl):
    prefix = tmp_path / "install"
    config = prefix / "data/config/agent_config.yaml"
    unit = _unit_dir(tmp_path) / _UNIT
    unit.write_text(_unit_text(f"ExecStart={prefix}/bin/my-agent --config {config} gateway supervisor"), encoding="utf-8")
    drop = unit.with_name(_UNIT + ".d")
    drop.mkdir()
    override = drop / "override.conf"
    override.write_text(f"[Service]\nExecStart=\nExecStart={prefix}/bin/my-agent --config {config} gateway supervisor "
                        "--heartbeat-timeout 600 --check-interval 30\n", encoding="utf-8")
    before = (unit.read_bytes(), override.read_bytes())
    plan = installer.plan_supervisor_unit_reconcile(prefix, _UNIT)
    installer.apply_supervisor_unit_reconcile(plan)
    assert plan["unit_after"] is None and (unit.read_bytes(), override.read_bytes()) == before
    assert fake_systemctl == []
    # 运维 drop-in 自己钉死旧版本路径：停任何服务前拒绝，且不改写任何文件。
    override.write_text(f"[Service]\nExecStart=\nExecStart={prefix}/releases/old.1/runtime/bin/python3 -m agent_py_agent "
                        "gateway supervisor --heartbeat-timeout 600\n", encoding="utf-8")
    pinned = override.read_bytes()
    with pytest.raises(ValueError, match="override.conf"):
        installer.plan_supervisor_unit_reconcile(prefix, _UNIT)
    assert (unit.read_bytes(), override.read_bytes()) == (before[0], pinned)
    assert fake_systemctl == []


@pytest.mark.parametrize("where", ["unit", "drop_in"])
def test_units_of_other_installations_are_never_touched(tmp_path, fake_systemctl, where):
    prefix = tmp_path / "install"
    other = tmp_path / "other-install"
    unit = _unit_dir(tmp_path) / _UNIT
    foreign = f"ExecStart={other}/releases/v9/runtime/bin/python3 -m agent_py_agent gateway supervisor"
    unit.write_text(_unit_text(foreign if where == "unit" else f"ExecStart={other}/bin/my-agent gateway supervisor"),
                    encoding="utf-8")
    files = [unit]
    if where == "drop_in":
        drop = unit.with_name(_UNIT + ".d")
        drop.mkdir()
        (drop / "override.conf").write_text(f"[Service]\nExecStart=\n{foreign} --check-interval 30\n",
                                            encoding="utf-8")
        files.append(drop / "override.conf")
    before = [path.read_bytes() for path in files]
    plan = installer.plan_supervisor_unit_reconcile(prefix, _UNIT)
    installer.apply_supervisor_unit_reconcile(plan)
    assert plan["unit_after"] is None and [path.read_bytes() for path in files] == before
    assert fake_systemctl == []


@pytest.mark.parametrize("install_fails", [False, True])
def test_update_orders_reconcile_between_stop_and_switch_and_rolls_back(tmp_path, monkeypatch, fake_systemctl,
                                                                         install_fails, capsys):
    prefix = tmp_path / "install"
    (prefix).mkdir()
    (prefix / installer.MARKER).write_text("{}", encoding="utf-8")
    unit = _unit_dir(tmp_path) / _UNIT
    original = _unit_text(f'ExecStart=:"{prefix}/releases/old.1/runtime/bin/python3" "-m" "agent_py_agent" '
                          '"gateway" "supervisor"').encode("utf-8")
    unit.write_bytes(original)
    events = []
    monkeypatch.setattr(sys, "argv", ["installer", "--update"])
    monkeypatch.setattr(installer, "resolve_install_prefix", lambda _requested: prefix)
    monkeypatch.setattr(installer, "verify", lambda _root: {"version": "test.2"})
    monkeypatch.setattr(installer, "assert_interactive_processes_exited", lambda _prefix: None)
    monkeypatch.setattr(installer, "_update_service_paths", lambda _prefix: SimpleNamespace(root=tmp_path / "svc"))
    monkeypatch.setattr(installer, "_supervisor_unit_name", lambda _root: _UNIT)
    monkeypatch.setattr(installer, "_supervisor_unit_release", lambda _prefix, _unit: "old.1")

    def update_services(_prefix, *, restore=None):
        events.append(("restore" if restore else "stop", unit.read_bytes() == original))
        return ("services",)

    def install(_bundle, _prefix):
        events.append(("install", unit.read_bytes() == original))
        if install_fails:
            raise ValueError("切换失败")
        return {"version": "test.2", "prefix": str(prefix), "data": str(prefix / "data")}

    monkeypatch.setattr(installer, "update_services", update_services)
    monkeypatch.setattr(installer, "install", install)
    monkeypatch.setattr(installer, "_linux_bwrap_preflight", lambda _prefix: None)
    monkeypatch.setattr(installer, "skill_link_preflight", lambda _prefix: events.append(("preflight", True)) or [
        {"path": "shared/skills/linked", "code": "SKILL_PATH_ESCAPE", "message": "symlink rejected"}])
    assert installer.main() == (1 if install_fails else 0)
    # 链接 Skill 预检与 unit 核对都在停服务前（未写盘）→ 停服务 → 修 unit 并 reload → 切换 current → 恢复服务。
    assert events[:3] == [("preflight", True), ("stop", True), ("install", False)]
    assert events[3] == ("restore", install_fails)
    printed = capsys.readouterr().out
    assert "shared/skills/linked（SKILL_PATH_ESCAPE" in printed and "正在运行发行 old.1" in printed
    assert (unit.read_bytes() == original) is install_fails
    # 装完只再问一次守望服务有没有启用（用来决定要不要提示），不改动任何服务。
    asked = [] if install_fails else [["--user", "is-enabled", _UNIT]]
    assert fake_systemctl == [["--user", "daemon-reload"]] * (2 if install_fails else 1) + asked


def test_update_step_diagnostics_name_the_step_wait_and_timeout(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(installer.subprocess, "run", lambda command, **kwargs: subprocess.CompletedProcess(command, 3))
    with pytest.raises(ValueError) as caught:
        installer._run_update_commands(tmp_path, [["gateway", "start", "--ready-timeout", "60"]])
    message = str(caught.value)
    assert message.startswith("原实例服务控制未完成：gateway start")
    assert "等待 Gateway HTTP 就绪，超时 60 秒" in message and "退出码 3" in message and "gateway status" in message
    printed = capsys.readouterr().out
    assert "离线更新步骤：gateway start（等待 Gateway HTTP 就绪，超时 60 秒）" in printed


def test_skill_link_preflight_lists_link_entries_without_writing(tmp_path):
    from agent_py_agent.agent.user_space.home_layout import home_paths

    prefix = tmp_path / "install"
    (prefix / "data/config").mkdir(parents=True)
    (prefix / "data/config/agent_config.yaml").write_text('my_agent_home: ""\n', encoding="utf-8")
    shared = home_paths(prefix / "data").shared_skills_dir
    external = tmp_path / "external-skill"
    external.mkdir()
    (external / "SKILL.md").write_text("---\nname: external\n---\n", encoding="utf-8")
    for name in ("good", "hard"):
        (shared / name).mkdir(parents=True)
    (shared / "good/SKILL.md").write_text("---\nname: good\n---\n", encoding="utf-8")
    installer.os.link(external / "SKILL.md", shared / "hard/SKILL.md")
    (shared / "linked").symlink_to(external, target_is_directory=True)
    before = sorted(str(path) for path in shared.rglob("*"))
    found = installer.skill_link_preflight(prefix)
    assert sorted((entry["path"], entry["code"]) for entry in found) == sorted([
        (str(shared / "hard/SKILL.md"), "SKILL_PATH_ESCAPE"), (str(shared / "linked"), "SKILL_PATH_ESCAPE")])
    assert sorted(str(path) for path in shared.rglob("*")) == before


@pytest.mark.parametrize("state,running", [("active", True), ("activating", True), ("reloading", True),
                                           ("inactive", False), ("failed", False), ("deactivating", False)])
def test_auto_restart_window_counts_as_running_so_the_unit_is_stopped(tmp_path, monkeypatch, state, running):
    monkeypatch.setattr(installer.shutil, "which", lambda name: "/usr/bin/systemctl")
    seen = []

    def run(command, **kwargs):
        seen.append(command)
        return subprocess.CompletedProcess(command, 0 if state == "active" else 3, stdout=state + "\n")

    monkeypatch.setattr(installer.subprocess, "run", run)
    assert installer._supervisor_unit_state(tmp_path) == (running, _UNIT)
    assert seen == [["systemctl", "--user", "is-active", _UNIT]]


def test_unit_main_process_release_is_read_from_proc(tmp_path, monkeypatch):
    prefix = tmp_path / "install"
    python = prefix / "releases/old.1/runtime/bin/python3"
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    proc = tmp_path / "proc"
    (proc / "4321").mkdir(parents=True)
    (proc / "4321/exe").symlink_to(python)
    monkeypatch.setattr(installer.shutil, "which", lambda name: "/usr/bin/systemctl")
    replies = {"4321": "4321\n", "0": "0\n"}
    for pid, expected in (("4321", "old.1"), ("0", None)):
        monkeypatch.setattr(installer.subprocess, "run", lambda command, reply=replies[pid], **kwargs:
                            subprocess.CompletedProcess(command, 0, stdout=reply))
        assert installer._supervisor_unit_release(prefix, _UNIT, proc_root=proc) == expected


def test_pinned_interpreter_flags_are_dropped_and_unknown_shapes_refuse(tmp_path, fake_systemctl):
    prefix = tmp_path / "install"
    unit = _unit_dir(tmp_path) / _UNIT
    python = f"{prefix}/releases/old.1/runtime/bin/python3"
    unit.write_text(_unit_text(f"ExecStart={python} -I -B -X utf8 -m agent_py_agent --config c.yaml gateway supervisor"),
                    encoding="utf-8")
    plan = installer.plan_supervisor_unit_reconcile(prefix, _UNIT)
    expected = f'ExecStart=:"{prefix}/bin/my-agent" "--config" "c.yaml" "gateway" "supervisor"'
    assert plan["unit_after"] == _unit_text(expected).encode("utf-8")
    console = f"ExecStart={prefix}/releases/old.1/runtime/bin/my-agent --config c.yaml gateway supervisor"
    unit.write_text(_unit_text(console), encoding="utf-8")
    assert installer.plan_supervisor_unit_reconcile(prefix, _UNIT)["unit_after"] == _unit_text(expected).encode("utf-8")
    unit.write_text(_unit_text(f"ExecStart={python} /opt/custom/run.py"), encoding="utf-8")
    original = unit.read_bytes()
    with pytest.raises(ValueError, match="形态无法识别"):
        installer.plan_supervisor_unit_reconcile(prefix, _UNIT)
    assert unit.read_bytes() == original and fake_systemctl == []
