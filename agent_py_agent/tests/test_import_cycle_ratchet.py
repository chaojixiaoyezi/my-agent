"""验证真实源码树上的延迟导入、分层和依赖环收缩。"""
import json
from pathlib import Path

from scripts.check_import_boundaries import BASELINE_REL, check_import_boundaries, main


def _write(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _freeze(root: Path, capsys) -> dict:
    main(["--repo-root", str(root), "--snapshot"])
    baseline = json.loads(capsys.readouterr().out)
    _write(root, BASELINE_REL, json.dumps(baseline))
    return baseline


def test_scope_and_type_guards_preserve_actual_runtime_cycles(tmp_path, capsys):
    _write(tmp_path, "agent_py_agent/agent/first.py", (
        "import typing as t\n"
        "from typing import TYPE_CHECKING as only_types\n"
        "if only_types:\n"
        "    from . import type_peer\n"
        "if not t.TYPE_CHECKING:\n"
        "    from . import runtime_peer\n"
        "else:\n"
        "    from . import type_peer\n"
        "class Adapter:\n"
        "    def call(self):\n"
        "        from . import deferred_peer\n"
    ))
    _write(tmp_path, "agent_py_agent/agent/type_peer.py", "from . import first\n")
    _write(tmp_path, "agent_py_agent/agent/runtime_peer.py", "class Driver:\n    from . import first\n")
    _write(tmp_path, "agent_py_agent/agent/deferred_peer.py", "from . import first\n")

    snapshot = _freeze(tmp_path, capsys)
    assert snapshot["eager_components"] == [[
        "agent_py_agent.agent.first", "agent_py_agent.agent.runtime_peer",
    ]]
    assert snapshot["full_components"] == [[
        "agent_py_agent.agent.deferred_peer", "agent_py_agent.agent.first", "agent_py_agent.agent.runtime_peer",
    ]]
    assert snapshot["cycle_closing_deferred"] == [[
        "agent_py_agent.agent.first", "agent_py_agent.agent.deferred_peer",
    ]]


def test_equal_size_new_cycle_rejected_and_pruning_cannot_add_debt(tmp_path, capsys):
    a, b, c, d = [f"agent_py_agent/agent/{name}.py" for name in ("a", "b", "c", "d")]
    _write(tmp_path, a, "from . import b\n")
    _write(tmp_path, b, "def run():\n    from . import a\n")
    _write(tmp_path, c, "from . import d\n")
    _write(tmp_path, d, "")
    _freeze(tmp_path, capsys)
    debt_before = (tmp_path / BASELINE_REL).read_bytes()
    assert check_import_boundaries(tmp_path) == []

    _write(tmp_path, b, "")
    _write(tmp_path, d, "def run():\n    from . import c\n")
    assert main(["--repo-root", str(tmp_path), "--prune-baseline", "--json"]) == 1
    assert {row["code"] for row in json.loads(capsys.readouterr().out)} == {
        "NEW_RUNTIME_IMPORT_COMPONENT", "NEW_CYCLE_CLOSING_DEFERRED_IMPORT",
    }
    assert (tmp_path / BASELINE_REL).read_bytes() == debt_before

    _write(tmp_path, d, "")
    assert main(["--repo-root", str(tmp_path), "--prune-baseline", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    baseline = json.loads((tmp_path / BASELINE_REL).read_text())
    assert baseline["full_components"] == baseline["cycle_closing_deferred"] == []

    _write(tmp_path, b, "def run():\n    from . import a\n")
    assert check_import_boundaries(tmp_path)


def test_rebound_type_guard_does_not_hide_runtime_dependency(tmp_path):
    source = "agent_py_agent/agent/first.py"
    _write(tmp_path, source, (
        "from typing import TYPE_CHECKING as guard\n"
        "guard = True\n"
        "if guard:\n"
        "    import agent_py_agent.cli\n"
    ))
    findings = check_import_boundaries(tmp_path)
    assert [(item.code, item.source, item.line) for item in findings] == [
        ("RUNTIME_IMPORTS_CLI", source, 4),
    ]


def test_deferred_rank_inversions_are_frozen_by_module_pair(tmp_path, capsys):
    settings = "agent_py_agent/agent/settings/options.py"
    _write(tmp_path, settings, "def run():\n    from ..user_space import owners\n")
    _write(tmp_path, "agent_py_agent/agent/user_space/owners.py", "")
    _write(tmp_path, "agent_py_agent/agent/user_space/subscriptions.py", "")
    findings = check_import_boundaries(tmp_path)
    assert [(item.code, item.source, item.target, item.line) for item in findings] == [
        ("IMPORT_PACKAGE_RANK_INVERSION", settings, "agent_py_agent.agent.user_space.owners", 2),
    ]
    _freeze(tmp_path, capsys)
    assert check_import_boundaries(tmp_path) == []
    _write(tmp_path, settings, "def run():\n    from ..user_space import subscriptions\n")
    findings = check_import_boundaries(tmp_path)
    assert len(findings) == 1 and findings[0].target.endswith(".subscriptions")


def test_deep_deferred_component_does_not_depend_on_python_recursion_limit(tmp_path, capsys):
    length = 1050
    for number in range(length):
        _write(tmp_path, f"agent_py_agent/agent/node{number}.py", (
            f"def run():\n    from . import node{(number + 1) % length}\n"
        ))
    snapshot = _freeze(tmp_path, capsys)
    assert not snapshot["eager_components"] and not snapshot["cycle_closing_deferred"]
    assert len(snapshot["full_components"]) == 1
    assert len(snapshot["full_components"][0]) == length
    assert check_import_boundaries(tmp_path) == []
