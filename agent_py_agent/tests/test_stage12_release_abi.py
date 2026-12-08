import shlex
import sys
import sysconfig

import pytest

from scripts.private_release import build


def test_default_release_probe_uses_the_bundled_abi(tmp_path):
    free_threaded = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
    layout = f"python{sys.version_info.major}.{sys.version_info.minor}{'t' if free_threaded else ''}"
    package = tmp_path / "runtime/lib" / layout / "site-packages/agent_py_agent"
    package.mkdir(parents=True)
    interpreter = tmp_path / "runtime/bin/python3"
    interpreter.parent.mkdir()
    interpreter.symlink_to(sys.executable)

    # 发行只接受自由线程 ABI：GIL 构建默认拒绝，自由线程构建照常定位业务包。
    if not free_threaded:
        with pytest.raises(ValueError, match="RELEASE_FREE_THREADING_REQUIRED"):
            build._bundled_runtime(tmp_path)
        return
    _, discovered_package = build._bundled_runtime(tmp_path)

    assert discovered_package == package


# --require-free-threaded 只是兼容参数：传入与否都在改动发行目录前拒绝 GIL 运行时。
@pytest.mark.parametrize("flags", [[], ["--require-free-threaded"]], ids=["default", "compat_flag"])
def test_required_free_threaded_release_rejects_gil_before_mutating_bundle(tmp_path, monkeypatch, flags):
    bundle = tmp_path / "bundle"
    interpreter = bundle / "runtime/bin/python3"
    interpreter.parent.mkdir(parents=True)
    free_threaded = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
    options = " -X gil=1" if free_threaded else ""
    interpreter.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)}{options} "$@"\n')
    interpreter.chmod(0o755)
    output = tmp_path / "output"
    monkeypatch.setattr(sys, "argv", [
        "build.py", "--bundle", str(bundle), "--helpers", str(tmp_path), "--output", str(output),
        "--version", "test.abi", "--base-commit", "fixture", "--source-sha256", "0" * 64, *flags,
    ])

    with pytest.raises(ValueError, match=rf"RELEASE_FREE_THREADING_REQUIRED.*Py_GIL_DISABLED={int(free_threaded)}、GIL=True"):
        build.main()

    assert sorted(str(path.relative_to(bundle)) for path in bundle.rglob("*")) == [
        "runtime", "runtime/bin", "runtime/bin/python3",
    ]
    assert not output.exists()
