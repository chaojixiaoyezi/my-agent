"""本机候选同步以冻结源码构建 wheel，同步核验安装的两份构建身份。"""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

_SYNC = Path(__file__).resolve().parents[2] / "scripts/sync_local_runtime.sh"


@pytest.fixture
def candidate(tmp_path):
    repo = tmp_path / "source checkout"
    repo.mkdir()
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, env=env, text=True).strip()

    git("init", "-q")
    source = repo / "source.txt"
    source.write_text("committed")
    git("add", "source.txt")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "initial")
    head = git("rev-parse", "HEAD")
    source.write_text("uncommitted")

    runtime = tmp_path / "candidate runtime"
    site = runtime / "lib/site-packages"
    dist_info = site / "my_agent-0.3.0.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "METADATA").write_text("Name: my-agent\nVersion: 0.3.0\n")
    (site / "my_agent_sqlite-3.53.1.1.dist-info").mkdir()
    (site / "my_agent_sqlite-3.53.1.1.dist-info/METADATA").write_text("Name: my-agent-sqlite\nVersion: 3.53.1.1\n")
    old_sha = "a" * 40
    (dist_info / "my-agent-release.json").write_text(json.dumps({"commit": old_sha, "git_sha": old_sha}))
    (runtime / "my-agent-release.json").write_text(json.dumps({"commit": "b" * 40, "git_sha": "c" * 40}))
    driver = tmp_path / "candidate_interpreter.py"
    driver.write_text(
        """
import json
import os
import sys
import sysconfig
from pathlib import Path

runtime = Path(os.environ["CANDIDATE"])
site = runtime / "lib/site-packages"
args = sys.argv[1:]
if args[:4] == ["-I", "-m", "pip", "wheel"]:
    print("Processing source checkout")
    if os.environ.get("FAIL_WHEEL"):
        sys.exit(42)
    args = args[1:]
    assert args[3] == "--no-deps"
    assert Path(args[4], "source.txt").read_text() == "committed"
    assert not Path(args[4], ".git").exists()
    assert "GIT_DIR" not in os.environ
    assert "PYTHONHOME" not in os.environ
    assert "PYTHONPATH" not in os.environ
    assert args[5] == "--wheel-dir"
    wheel = Path(args[6], "my_agent-0.3.0-py3-none-any.whl")
    wheel.write_text(os.environ["MY_AGENT_GIT_SHA"])
elif args[:4] == ["-I", "-m", "pip", "install"]:
    print("Processing my_agent wheel")
    if os.environ.get("FAIL_INSTALL"):
        sys.exit(53)
    args = args[1:]
    assert args[3:-1] == ["--no-compile", "--no-deps", "--force-reinstall"]
    assert {key: value for key, value in os.environ.items() if key.startswith("PIP_")} == {
        "PIP_CONFIG_FILE": os.devnull,
    }
    assert "PYTHONHOME" not in os.environ
    assert "PYTHONPATH" not in os.environ
    sha = Path(args[-1]).read_text()
    stamp = json.dumps({"commit": sha, "git_sha": sha})
    (runtime / "my-agent-release.json").write_text(stamp)
    if not os.environ.get("KEEP_STALE_STAMP"):
        (site / "my_agent-0.3.0.dist-info/my-agent-release.json").write_text(stamp)
else:
    assert args[0] == "-IB"
    sys.prefix = str(runtime)
    # 只替换候选的 data/purelib；其余路径（配置变量初始化要用 stdlib 等）仍走真实实现。
    real_get_path = sysconfig.get_path
    sysconfig.get_path = lambda name, *rest, **options: (
        str({"data": runtime, "purelib": site}[name]) if name in ("data", "purelib") else real_get_path(name, *rest, **options))
    if args[1] == "-c":
        sys.argv = ["-c", *args[3:]]
        exec(args[2])
    else:
        assert args[1] == "-"
        sys.argv = args[1:]
        exec(sys.stdin.read())
"""
    )
    bin_dir = runtime / "bin"
    bin_dir.mkdir()
    python = bin_dir / "python3"
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -IB {shlex.quote(str(driver))} "$@"\n')
    python.chmod(0o755)
    foreign = str(tmp_path / "foreign")
    shared_env = {
        **env,
        "CANDIDATE": str(runtime),
        "GIT_DIR": str(tmp_path / "foreign.git"),
        "MY_AGENT_GIT_SHA": old_sha,
        "PIP_CONFIG_FILE": str(tmp_path / "foreign-pip.conf"),
        "PIP_PREFIX": foreign,
        "PIP_ROOT": foreign,
        "PIP_TARGET": foreign,
        "PIP_USER": "1",
        "PYTHONHOME": foreign,
        "PYTHONPATH": foreign,
    }
    return repo, runtime, dist_info, shared_env, head


@pytest.mark.parametrize("stale_wheel_stamp", [False, True])
def test_sync_checks_frozen_commit_against_both_installed_stamps(candidate, stale_wheel_stamp):
    repo, runtime, dist_info, env, head = candidate
    if stale_wheel_stamp:
        env["KEEP_STALE_STAMP"] = "1"
    invocation = subprocess.run(
        ["bash", str(_SYNC), str(runtime), str(repo)],
        env=env, text=True, capture_output=True, timeout=30,
    )
    expected = {"commit": head, "git_sha": head}
    assert json.loads((runtime / "my-agent-release.json").read_bytes()) == expected
    installed_stamp = json.loads((dist_info / "my-agent-release.json").read_bytes())
    if stale_wheel_stamp:
        assert installed_stamp != expected
        assert invocation.returncode != 0
        assert "SHA 未同时匹配冻结提交" in invocation.stderr
        assert invocation.stdout == ""
    else:
        assert installed_stamp == expected
        assert invocation.returncode == 0, invocation.stderr
        assert json.loads(invocation.stdout) == {"git_sha": head, "runtime_prefix": str(runtime)}
    assert "Processing source checkout" in invocation.stderr
    assert "Processing my_agent wheel" in invocation.stderr


def test_sync_refuses_a_candidate_without_the_sqlite_repair(candidate):
    repo, runtime, _, env, _ = candidate
    (runtime / "lib/site-packages/my_agent_sqlite-3.53.1.1.dist-info/METADATA").unlink()
    (runtime / "lib/site-packages/my_agent_sqlite-3.53.1.1.dist-info").rmdir()
    before = (runtime / "my-agent-release.json").read_bytes()
    invocation = subprocess.run(
        ["bash", str(_SYNC), str(runtime), str(repo)], env=env, text=True, capture_output=True, timeout=30,
    )
    assert invocation.returncode == 1 and invocation.stdout == ""
    assert "没有装 SQLite 修复模块" in invocation.stderr
    assert (runtime / "my-agent-release.json").read_bytes() == before


@pytest.mark.parametrize(("failure", "code", "last_message"), [
    ("FAIL_WHEEL", 42, "Processing source checkout"),
    ("FAIL_INSTALL", 53, "Processing my_agent wheel"),
])
def test_sync_keeps_pip_failure_code_and_empty_stdout(candidate, failure, code, last_message):
    repo, runtime, _, env, _ = candidate
    invocation = subprocess.run(
        ["bash", str(_SYNC), str(runtime), str(repo)],
        env={**env, failure: "1"}, text=True, capture_output=True, timeout=30,
    )

    assert invocation.returncode == code
    assert invocation.stdout == ""
    assert invocation.stderr.rstrip().endswith(last_message)
