"""核对同一目标的两条启动依据，只用合成路径和固定的进程记录。"""

from pathlib import Path

import pytest

from agent_py_agent.agent.common.runtime_launch_paths import RuntimeLayout
from agent_py_agent.agent.common.runtime_process_discovery import (
    FenceResult,
    RuntimeProcess,
    classify_runtime_process,
)
from agent_py_agent.agent.user_space.storage_activation import _ReleaseLayout
from agent_py_agent.cli import storage_export as cli

_ROOT = Path("/fixture")
_RELEASES = _ROOT / "releases"
_RELEASE = _ReleaseLayout(_RELEASES / "v1", _ROOT, _RELEASES)
_IMAGE = _RELEASE.target / "runtime/bin/python3.14t"


def _record(layout, executable, argv0, pid=11, start_ns=4000):
    data = bytearray(bytes(argv0))
    clue = layout.argument(data, 0, len(data), 0)
    assert clue.kind == "target" and clue.reason == "argv_path"
    return classify_runtime_process(layout, 1000, pid, start_ns, executable, None, arguments=clue)


def test_plain_runtime_preserves_verified_image():
    layout = RuntimeLayout(_ROOT / "runtime-v1", _ROOT)
    image = layout.target / "bin/python"
    assert _record(layout, image, image) == RuntimeProcess(
        11, 4000, Path("runtime-v1"), "target", "exec_path"
    )


@pytest.mark.parametrize("prefix", [_RELEASE.target, _ROOT / "current"])
def test_release_preserves_verified_image(prefix):
    argv0 = prefix / "runtime/bin/python3"
    assert _record(_RELEASE, _IMAGE, argv0) == RuntimeProcess(
        11, 4000, Path("v1"), "target", "exec_path"
    )


def test_verified_release_records_satisfy_precheck():
    argv0 = _RELEASE.target / "runtime/bin/python3"
    own = _record(_RELEASE, _IMAGE, argv0)
    members = (
        cli._ServiceIdentity(12, "test", 2, -2000),
        cli._ServiceIdentity(13, "test", 3, -1000),
    )
    services = tuple(
        _record(_RELEASE, _IMAGE, argv0, member.pid, own.start_ns + member.relative_ns)
        for member in members
    )
    scan = FenceResult("ready", targets=(own, *services))
    assert cli._precheck(scan, Path("v1"), own.pid, members) == (own, "")
