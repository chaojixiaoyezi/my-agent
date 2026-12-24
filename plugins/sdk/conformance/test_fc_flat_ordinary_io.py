"""脱离宿主安装 SDK，核对正常小文件、分块文件和字典路径键。"""

from __future__ import annotations

import os
import subprocess
import sys
import venv

import pytest

from scripts.build_plugin_api import build_plugin_api


@pytest.fixture(scope="module")
def sdk_python(tmp_path_factory):
    root = tmp_path_factory.mktemp("flat-sdk")
    wheel = build_plugin_api(root / "wheels")
    env = root / "env"
    venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(env)
    python = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    subprocess.run(
        [sys.executable, "-m", "pip", "--isolated", "--disable-pip-version-check", "--python", str(python),
         "install", "--no-index", "--no-deps", "--no-cache-dir", str(wheel)],
        cwd=root, check=True,
    )
    return python


def run_sdk(python, cwd, source):
    result = subprocess.run([str(python), "-c", source], cwd=cwd, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_flat_modules_do_not_need_host(sdk_python, tmp_path):
    run_sdk(sdk_python, tmp_path, """
import importlib.util
assert importlib.util.find_spec("agent_py_agent") is None
from my_agent_plugin_api import nofollow_fs, path_access_policy, workspace_read_context, workspace_write_context
assert nofollow_fs.is_real_path is path_access_policy.is_real_path
""")


@pytest.mark.parametrize("size", [0, 13, 1048593])
def test_stable_read_at_exact_limit(sdk_python, tmp_path, size):
    data = (bytes(range(256)) * ((size + 255) // 256))[:size]
    (tmp_path / "记录.bin").write_bytes(data)
    run_sdk(sdk_python, tmp_path, """
from pathlib import Path
from my_agent_plugin_api.nofollow_fs import read_bytes_beneath
p = Path("记录.bin")
data = p.read_bytes()
assert read_bytes_beneath(Path.cwd(), (p.name,), max_bytes=len(data)) == data
""")


def test_stable_read_limit_error(sdk_python, tmp_path):
    (tmp_path / "sample.bin").write_bytes(b"abc")
    run_sdk(sdk_python, tmp_path, """
from pathlib import Path
from my_agent_plugin_api.nofollow_fs import ManagedFileReadLimitExceeded, read_bytes_beneath
try:
    read_bytes_beneath(Path.cwd(), ("sample.bin",), max_bytes=2)
except ManagedFileReadLimitExceeded as exc:
    assert (str(exc), exc.max_bytes, exc.observed_bytes) == ("managed file exceeds read limit", 2, 3)
else:
    raise AssertionError("expected the declared three-byte file to exceed two bytes")
""")


def test_ordinary_path_keys_agree_with_pathlib(sdk_python, tmp_path):
    (tmp_path / "排班.txt").write_text("上午", encoding="utf-8")
    run_sdk(sdk_python, tmp_path, """
from pathlib import Path
from my_agent_plugin_api.path_access_policy import real_path
for path in (Path.cwd(), Path("排班.txt"), Path.cwd() / "排班.txt", Path.cwd() / "明日.txt", Path.cwd() / "下周" / "排班.txt"):
    keys = {path.resolve(): "value"}
    assert keys[real_path(path)] == "value"
    if path.exists():
        assert keys[real_path(path, strict=True)] == "value"
    else:
        try:
            path.resolve(strict=True)
        except FileNotFoundError as expected:
            try:
                real_path(path, strict=True)
            except FileNotFoundError as actual:
                assert (actual.errno, actual.filename) == (expected.errno, expected.filename)
            else:
                raise AssertionError("expected FileNotFoundError for a missing strict path")
""")
