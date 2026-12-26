"""路由清单里的重复声明只查一次，命中文件仍独立核实边界。"""
import os
from pathlib import Path

import pytest

from agent_py_agent.agent.common.step_looks import one_step
from agent_py_agent.agent.memory_routing._context_paths import _read_targets_from_matches
from agent_py_agent.agent.memory_routing.models import MemoryRoute, MemoryRouteMatch
from agent_py_agent.agent.memory_routing.validator import validate_routes


@pytest.mark.parametrize("n", [4500, 45000])
def test_repeated_authorities(tmp_path, monkeypatch, n):
    root = tmp_path.resolve() / "rules"
    root.mkdir()
    paths = [root / f"{i}.md" for i in range(9)]
    for path in paths:
        path.write_text("规则")
    routes = [MemoryRoute(str(i), "主题", [str(i)], source_file=paths[i % len(paths)].name) for i in range(n)]
    calls = []
    resolve, lstat, stat = Path.resolve, os.lstat, os.stat

    def counted(function):
        def call(path, *args, **kwargs):
            calls.append(function.__name__)
            return function(path, *args, **kwargs)
        return call

    with one_step():
        with monkeypatch.context() as watch:
            watch.setattr(Path, "resolve", counted(resolve))
            watch.setattr(os, "lstat", counted(lstat))
            watch.setattr(os, "stat", counted(stat))
            assert validate_routes(routes, root) == []
            before = len(calls)
            assert validate_routes(routes, root) == []
        print("routes", n, before, len(calls))
        assert before < 100 and len(calls) == before
        paths[0].unlink()
        paths[0].symlink_to(tmp_path / "outside")
        findings = []
        assert not _read_targets_from_matches([MemoryRouteMatch(routes[0], 1)], root, findings)
        assert "escapes root" in findings[0]
    paths[1].unlink()
    paths[2].unlink()
    paths[2].mkdir()
    with one_step():
        findings = validate_routes(routes[:3], root)
        assert len(findings) == 3
        assert "escapes root" in findings[0] and "does not exist" in findings[1] and "not a file" in findings[2]
