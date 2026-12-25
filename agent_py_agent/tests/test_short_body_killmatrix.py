"""K2a 离线矩阵：在指定的临时测试机上每轮各点各户一次，扩展档十次。"""
from __future__ import annotations

import os
import sys

import pytest

from agent_py_agent.tests import _short_body_killmatrix as matrix

pytestmark = pytest.mark.skipif(
    matrix.LAB is None or sys.platform != "darwin" or os.environ.get("TMPDIR") != str(matrix.LAB / "tmp"),
    reason="需要 MY_AGENT_K2A_LAB 指向专用临时合成目录和 rel1215e 归档，不能传入现有数据目录",
)
_RUNS = {"1": 1, "10": 10}[os.environ.get("K2A_MATRIX_RUNS", "1")]


@pytest.fixture(scope="module")
def fixture_home():
    return matrix.template()


@pytest.mark.parametrize("trial", range(_RUNS))
@pytest.mark.parametrize("owner", range(2))
@pytest.mark.parametrize("point", matrix.POINTS)
def test_interrupted_short_body_lifecycle(fixture_home, point, owner, trial):
    result = matrix.run_case(fixture_home, point, owner, trial)
    assert result["recover"]["rc"] == 0
    retry = result["rerun"]
    assert (retry["rc"], retry["reason"], retry["restored"]) == (0, "handed_off", 0), retry
    assert retry["unchanged_nodes"] > 0
