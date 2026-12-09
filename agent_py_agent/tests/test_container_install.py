"""一键容器安装器：默认镜像构建、自检和透明 CLI 包装器。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest


@pytest.mark.parametrize("dependency_check", [0, 17])
def test_host_install_selects_supported_abi_and_preserves_existing_venv(tmp_path, dependency_check):
    repo = Path(__file__).resolve().parents[2]
    script = (repo / "install.sh").read_text().rsplit('\nmain "$@"', 1)[0]
    commands = tmp_path / "commands"
    commands.mkdir()
    free_threaded = sysconfig.get_config_var("Py_GIL_DISABLED")
    layout = "3.14t" if free_threaded else "3.14"
    (commands / f"python{layout}").symlink_to(sys.executable)
    # 安装器按 python3.14 → python3.14t → python3 取第一个 ≥3.14 的解释器；PATH 仍含 /usr/bin，
    # 宿主自带的 python3.14（如 ubuntu 26.04 runner）会抢在 3.14t 之前被选中。把排在测试解释器前面和
    # 后面的候选名都遮成旧版本，只让本测试提供的解释器满足条件。
    for name in ("python3.14", "python3"):
        if name == f"python{layout}":
            continue
        old_python = commands / name
        old_python.write_text("#!/bin/sh\nprintf '3.12\\n'\n")
        old_python.chmod(0o755)
    legacy = tmp_path / ".venv"
    (legacy / "bin").mkdir(parents=True)
    (legacy / "keep").write_text("legacy install")
    (legacy / "bin/my-agent").write_text("legacy launcher")
    launcher = tmp_path / "bin/my-agent"
    launcher.parent.mkdir()
    launcher.symlink_to(legacy / "bin/my-agent")
    result = subprocess.run(
        ["bash", "-c", script + r"""
# 避免为此回归联网。venv 和链接仍由原安装器调用。
log() {
  if [[ "$1" = "安装 my-agent"* ]]; then
    printf '#!/bin/sh\n[ "$1" != check ] || exit "$PACKAGING_TEST_PIP_CHECK"\n' > "$VENV_DIR/bin/pip"
    printf '#!/bin/sh\nexit 0\n' > "$VENV_DIR/bin/my-agent"
    chmod +x "$VENV_DIR/bin/pip" "$VENV_DIR/bin/my-agent"
  fi
}
ensure_python
install_host
"""],
        env={**os.environ, "HOME": str(tmp_path), "MYAGENT_SRC_DIR": str(tmp_path),
             "MYAGENT_BIN_DIR": str(launcher.parent), "PATH": f"{commands}:/usr/bin:/bin",
             "PACKAGING_TEST_PIP_CHECK": str(dependency_check)},
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == dependency_check, result.stderr
    assert (legacy / "keep").read_text() == "legacy install"
    selected = f".venv-{layout}" if dependency_check == 0 else ".venv"
    assert launcher.resolve() == tmp_path / selected / "bin/my-agent"


def test_host_install_rejects_an_unsupported_interpreter_before_writing(tmp_path):
    repo = Path(__file__).resolve().parents[2]
    commands = tmp_path / "commands"
    commands.mkdir()
    old_python = commands / "python3"
    old_python.write_text("#!/bin/sh\nprintf '3.12\\n'\n")
    old_python.chmod(0o755)
    result = subprocess.run(
        ["/bin/bash", str(repo / "install.sh"), "--host"],
        env={**os.environ, "HOME": str(tmp_path), "MYAGENT_SRC": str(repo),
             "MYAGENT_HOME_DIR": str(tmp_path / "agent"), "PATH": str(commands)},
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 1
    assert "Python ≥3.14" in result.stderr
    assert "python3(3.12)" in result.stderr
    assert not (tmp_path / "agent").exists()


@pytest.mark.parametrize("as_symlink", [False, True])
def test_obtain_source_never_deletes_non_checkout(tmp_path, as_symlink):
    repo = Path(__file__).resolve().parents[2]
    original = tmp_path / "documents"
    original.mkdir()
    sentinel = original / "keep.txt"
    sentinel.write_text("user-owned", encoding="utf-8")
    target = tmp_path / "source"
    if as_symlink:
        target.symlink_to(original, target_is_directory=True)
    else:
        target = original
    script = (repo / "install.sh").read_text().rsplit('\nmain "$@"', 1)[0]
    result = subprocess.run(
        ["bash", "-c", script + "\nobtain_source\n"],
        env={**os.environ, "MYAGENT_SRC": "", "MYAGENT_SRC_DIR": str(target),
             "MYAGENT_REPO": str(tmp_path / "unavailable-repository")},
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode != 0
    assert target.exists(), result.stderr
    assert sentinel.read_text() == "user-owned"


def test_container_install_builds_probes_and_writes_transparent_wrapper(tmp_path) -> None:
    repo = Path(__file__).resolve().parents[2]
    runtime = tmp_path / "fake-container-runtime"
    log = tmp_path / "runtime.log"
    runtime.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$*\" >>\"$FAKE_RUNTIME_LOG\"\n"
        "exit 0\n",
        encoding="utf-8",
    )
    runtime.chmod(0o755)
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(tmp_path),
            "FAKE_RUNTIME_LOG": str(log),
            "MYAGENT_SRC": str(repo),
            "MYAGENT_HOME_DIR": str(home),
            "MYAGENT_BIN_DIR": str(bin_dir),
            "MYAGENT_CONTAINER_RUNTIME": str(runtime),
            "MYAGENT_IMAGE": "my-agent:test",
        }
    )

    result = subprocess.run(
        ["bash", str(repo / "install.sh"), "--container"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    wrapper = (bin_dir / "my-agent").read_text(encoding="utf-8")
    assert "runtime run --rm" in wrapper
    assert "--read-only" in wrapper
    assert "seccomp=$SECCOMP_PROFILE" in wrapper
    assert "--volume \"$workspace:/workspace\"" in wrapper
    assert (home / "container-security" / "seccomp-bwrap.json").is_file()
    calls = log.read_text(encoding="utf-8")
    assert "build -f" in calls
    assert "agent_py_agent.agent.tooling.sandbox --quiet" in calls


def test_bwrap_seccomp_profile_keeps_default_deny_and_narrow_namespace_allowlist() -> None:
    repo = Path(__file__).resolve().parents[2]
    profile = json.loads((repo / "deploy" / "seccomp-bwrap.json").read_text(encoding="utf-8"))

    assert profile["defaultAction"] == "SCMP_ACT_ERRNO"
    extra = profile["syscalls"][0]
    assert extra["action"] == "SCMP_ACT_ALLOW"
    assert set(extra["names"]) == {
        "clone",
        "clone3",
        "mount",
        "pivot_root",
        "umount",
        "umount2",
        "unshare",
    }
    worker = (repo / "deploy" / "k8s" / "worker.yaml").read_text(encoding="utf-8")
    assert "type: Localhost" in worker
    assert "localhostProfile: my-agent/seccomp-bwrap.json" in worker
