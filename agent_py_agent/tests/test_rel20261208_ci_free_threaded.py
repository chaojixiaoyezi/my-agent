"""rel/20261208 S4 F3：CI 工作流只跑自由线程 3.14t，并在装完依赖后断言 GIL 关闭。

复现方法:
    cd <worktree> && python -m pytest agent_py_agent/tests/test_rel20261208_ci_free_threaded.py
"""
from __future__ import annotations

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GIL_ASSERT = "-c 'import sys; assert not sys._is_gil_enabled(), \"GIL is enabled\"'"


# ---------------------------------------------------------------------------------------------
# CI：除已是 3.14t 的 ft-314t.yml 外，四个工作流也只跑 3.14t，并在装完依赖后断言 GIL 关闭
# ---------------------------------------------------------------------------------------------

# 函数用途: 文本层校验工作流解释器版本与 GIL 断言步骤紧跟依赖安装（不依赖 YAML 库）。
@pytest.mark.parametrize("name,python", [
    ("test.yml", "python3"), ("full-tests.yml", "python3"), ("lint.yml", "python3"),
    ("cross-platform-guard.yml", "python"),
])
def test_ci_workflows_run_free_threaded_and_assert_gil_off(name, python):
    text = (REPO / ".github/workflows" / name).read_text(encoding="utf-8")
    versions = [line.split(":", 1)[-1].strip().strip("-").strip() for line in text.splitlines()
                if line.strip().startswith(("python-version:", '- "3.'))]
    assert '"3.14t"' in versions and '"3.14"' not in versions, versions
    steps = text.split("\n      - ")
    install = [index for index, step in enumerate(steps) if "pip install" in step]
    assert len(install) == 1
    assert steps[install[0] + 1].startswith("name: Assert the GIL stays disabled")
    assert f"run: {python} {GIL_ASSERT}" in steps[install[0] + 1]
