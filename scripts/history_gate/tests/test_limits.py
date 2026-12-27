"""核对单档上限、调低建议和双档退出码。"""

import json
import os
import sys
from io import StringIO
from pathlib import Path

import pytest

from scripts.history_gate import measure
from scripts.history_gate.compare import check_limits, read_limits


def test_one_size_limits_and_strict_lowering_threshold():
    ceilings = {"idle": 2000, "tools5": 4000, "first": 1000}
    totals = {"idle": 1700, "tools5": 4000, "first": 1000, "warm": 900_000}
    report = StringIO()
    assert check_limits(totals, ceilings, report) == 0
    assert report.getvalue() == ""
    totals.update(idle=1699, first=1001)
    assert check_limits(totals, ceilings, report) == 1
    assert "limit can be lowered to 1869" in report.getvalue()
    assert "first" in report.getvalue()
    assert ceilings["idle"] == 2000


def test_limits_require_exactly_one_row_per_window(tmp_path):
    path = Path(__file__).resolve().parents[1] / "limits.tsv"
    ceilings = read_limits(path)
    assert set(ceilings) == {"idle", "first", "plain", "tool", "tools5", "feishu", "terminal"}
    lines = path.read_text(encoding="utf-8").splitlines()
    invalid = tmp_path / "limits.tsv"
    for rows in (lines[:-1], [*lines, lines[-1]], [*lines, "warm\t1"], [*lines[:-1], "idle\t-1"]):
        invalid.write_text("\n".join(rows), encoding="utf-8")
        with pytest.raises(ValueError, match="limits.tsv"):
            read_limits(invalid)


@pytest.mark.parametrize("single", [False, True])
@pytest.mark.parametrize("broken_log", [False, True])
def test_cap_breach_does_not_hide_growth_or_start_extra_homes(tmp_path, monkeypatch, capsys, single, broken_log):
    limits = read_limits(Path(__file__).resolve().parents[1] / "limits.tsv")
    totals = dict(limits, first=limits["first"] + 1)
    order = []

    def collect(command, *, check):
        assert check
        scale = int(command[command.index("--collect") + 1])
        order.append(scale)
        n = 4500 * scale
        rows = {name: [["gateway", "(全部调用)", value]] for name, value in totals.items()}
        profile = {"conversations": n, "totals": totals, "feishu": rows.pop("feishu"), "counts": rows,
                   "log_errors": {"gateway": ['{"failed": 19}']} if broken_log else {},
                   "warm": [["gateway", "startup", n]]}
        (tmp_path / f"profile-{n}.json").write_text(json.dumps(profile), encoding="utf-8")

    monkeypatch.setattr(measure.subprocess, "run", collect)
    flags = ["--one-home"] if single else []
    monkeypatch.setattr(sys, "argv", ["measure.py", "--cache", str(tmp_path), *flags])
    previous = os.umask(0o077)
    try:
        assert measure.main() == (2 if broken_log else 1)
    finally:
        os.umask(previous)
    output = capsys.readouterr()
    assert "first" in output.err
    assert order == ([1] if single else [1, 10])
    assert ("tools5" in output.out) == (not single)
