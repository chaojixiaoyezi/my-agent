"""在未加载 pytest/conftest 的新解释器里验证导入不重新启用 GIL。"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

PROBE_TIMEOUT_SECONDS = 45
PROBE_PATH = Path(__file__).with_name("_import_probe.py")
REPO_ROOT = Path(__file__).resolve().parents[3]


def _probe(stage):
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(PROBE_PATH), stage], cwd=REPO_ROOT,
        capture_output=True, text=True, timeout=PROBE_TIMEOUT_SECONDS,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    observed = json.loads(result.stdout.splitlines()[-1])
    expected_root = REPO_ROOT / "agent_py_agent"
    assert Path(observed["source_root"]) == expected_root, (
        f"子探针包目录不符: expected={expected_root}, actual={observed['source_root']}"
    )
    expected_file = expected_root / "__init__.py"
    assert Path(observed["source_file"]) == expected_file, (
        f"子探针源码入口不符: expected={expected_file}, actual={observed['source_file']}"
    )
    assert observed["gil"] == observed["before"]
    return observed


def test_probe_rejects_receipt_from_wrong_source_root(monkeypatch, tmp_path):
    expected_root = REPO_ROOT / "agent_py_agent"
    wrong_root = tmp_path / "agent_py_agent"
    output = json.dumps({
        "before": False, "gil": False,
        "source_root": str(wrong_root),
        "source_file": str(expected_root / "__init__.py"),
    })
    monkeypatch.setattr(subprocess, "run", lambda args, **_: subprocess.CompletedProcess(args, 0, output, ""))

    with pytest.raises(AssertionError, match="子探针包目录不符") as rejected:
        _probe("image")
    assert f"expected={expected_root}" in str(rejected.value)
    assert f"actual={wrong_root}" in str(rejected.value)


def test_every_available_production_module_preserves_gil_state():
    observed = _probe("all")
    assert len(observed["imported"]) > 0
    for skipped in observed["skipped"]:
        assert skipped["module"].startswith("agent_py_agent.")
        assert skipped["missing_extra"]


@pytest.mark.parametrize("stage", ["crypto", "image", "sqlalchemy", "psycopg", "tui", "yaml", "lark"])
def test_first_lazy_extension_call_preserves_gil_state(stage):
    observed = _probe(stage)
    if observed["missing_extra"] is not None:
        pytest.skip(observed["missing_extra"])
    assert observed["stage"] == stage


@pytest.mark.skipif(sys.platform != "darwin", reason="Vision 是 macOS 原生 OCR")
def test_first_vision_ocr_preserves_gil_state_and_pixel_coordinates():
    observed = _probe("vision_ocr")
    assert observed["stage"] == "vision_ocr"
    assert observed["missing_extra"] is None


@pytest.mark.skipif(getattr(sys, "_is_gil_enabled", lambda: True)(), reason="仅无 GIL 解释器断言")
def test_free_threaded_interpreter_still_has_gil_disabled_after_lazy_calls():
    for stage in ("crypto", "image", "sqlalchemy", "psycopg", "tui", "yaml", "lark"):
        observed = _probe(stage)
        assert observed["before"] is False
        assert observed["gil"] is False
