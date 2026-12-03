"""用临时源码树验证导入边界对包和模块的识别。"""
from pathlib import Path

from scripts.check_import_boundaries import ImportBoundaryFinding, check_import_boundaries


def _write_source(root: Path, relative: str, content: str = "") -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_guard_resolves_package_imports_and_submodule_aliases(tmp_path):
    _write_source(tmp_path, "agent_py_agent/cli/__init__.py", "raise RuntimeError('源码只能静态读取')\n")
    _write_source(tmp_path, "agent_py_agent/cli/update.py")
    _write_source(tmp_path, "agent_py_agent/agent/__init__.py", "from .. import cli\n")
    source = "agent_py_agent/agent/business_spaces/ops.py"
    _write_source(tmp_path, source, (
        "import agent_py_agent.cli as interface\n"
        "from agent_py_agent.cli import update as installer\n"
        "from agent_py_agent.cli import legacy_export\n"
        "def deferred():\n"
        "    from ...cli import update\n"
        "    from ... import cli\n"
    ))

    assert check_import_boundaries(tmp_path) == [
        ImportBoundaryFinding("RUNTIME_IMPORTS_CLI", "agent_py_agent/agent/__init__.py", "agent_py_agent.cli", 1),
        ImportBoundaryFinding("RUNTIME_IMPORTS_CLI", source, "agent_py_agent.cli", 1),
        ImportBoundaryFinding("RUNTIME_IMPORTS_CLI", source, "agent_py_agent.cli.update", 2),
        ImportBoundaryFinding("RUNTIME_IMPORTS_CLI", source, "agent_py_agent.cli", 3),
        ImportBoundaryFinding("RUNTIME_IMPORTS_CLI", source, "agent_py_agent.cli.update", 5),
        ImportBoundaryFinding("RUNTIME_IMPORTS_CLI", source, "agent_py_agent.cli", 6),
    ]


def test_guard_distinguishes_symbols_and_similar_package_names(tmp_path):
    _write_source(tmp_path, "agent_py_agent/agent/common/__init__.py", "cli = object()\n")
    _write_source(tmp_path, "agent_py_agent/agent/common/installation.py")
    _write_source(tmp_path, "agent_py_agent/cli_helpers.py")
    _write_source(tmp_path, "agent_py_agent/agent/business_spaces/ops.py", (
        "from agent_py_agent.agent.common import cli, installation\n"
        "from agent_py_agent import cli_helpers\n"
    ))
    _write_source(tmp_path, "agent_py_agent/cli/update.py", "from ..agent.common import installation\n")

    assert check_import_boundaries(tmp_path) == []
