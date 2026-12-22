"""随包 SQLite 修复模块：启动钩子只认自己的库文件，没生效时 my-agent 说清楚并停下，出包前也会查。

修复本身（关文件时不再抹掉别的线程的锁）由 scripts/build_sqlite_module.py 编译时跑上游的竞态测试证明，这里不重复。
"""
from __future__ import annotations

import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.common import sqlite_repair
from agent_py_agent.agent.common.runtime_manifest import runtime_manifest
from scripts.private_release import build

_REPO = Path(__file__).resolve().parents[2]
_HOOK = _REPO / "scripts/sqlite_module/my_agent_sqlite/__init__.py"
_REPAIRED = next(iter(sqlite_repair.REPAIRED_SQLITE_SOURCE_IDS))
_BUILT_IN = "2026-05-05 10:34:17 c88b22011a54b4f6fbd149e9f8e4de77658ce58143a1af0e3785e4e6475127e9"


@pytest.fixture
def site(tmp_path):
    """装了修复模块的 site 目录；库文件由各用例自己决定放什么。"""
    (tmp_path / "my_agent_sqlite").mkdir()
    (tmp_path / "my_agent_sqlite/__init__.py").write_text(_HOOK.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "0_my_agent_sqlite.pth").write_text("import my_agent_sqlite\n")
    info = tmp_path / "my_agent_sqlite-3.53.1.1.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.4\nName: my-agent-sqlite\nVersion: 3.53.1.1\n")
    return tmp_path


# -S：不让测试解释器自己装的修复模块先占位；site 目录由探针显式加入，和正常启动走同一段 .pth 逻辑。
def _start(site, code):
    boot = f"import site, sys; sys.path.insert(0, {str(_REPO)!r}); site.addsitedir({str(site)!r}); "
    return subprocess.run([sys.executable, "-I", "-B", "-S", "-c", boot + code], capture_output=True, text=True, timeout=60)


def test_broken_library_fails_the_import_instead_of_falling_back(site):
    result = _start(site, "import sqlite3")
    assert result.returncode == 1
    assert "ImportError" in result.stderr and "my_agent_sqlite/_sqlite3" in result.stderr


@pytest.mark.parametrize("damage", ["library", "hook", "package"])
def test_every_command_stops_with_one_sentence_when_the_module_is_not_in_use(site, damage):
    if damage != "library":  # 库文件从未放进来，本身就是坏的；另外两种坏法连钩子都没有生效。
        (site / "0_my_agent_sqlite.pth").unlink()
    if damage == "package":
        (site / "my_agent_sqlite/__init__.py").unlink()
    result = _start(site, "from agent_py_agent.__main__ import main; sys.exit(main(['--version']))")
    assert result.returncode == 1 and result.stdout == ""
    assert result.stderr.startswith("SQLITE_REPAIR_NOT_LOADED") and "请重新安装" in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("command", [["gateway", "stop"], ["--config", "x.yaml", "adapter", "stop"], ["gateway", "supervisor-stop"]])
@pytest.mark.parametrize("damage", ["library", "hook"])
def test_stop_commands_still_run_so_that_a_damaged_version_can_be_replaced(site, command, damage):
    if damage == "hook":
        (site / "0_my_agent_sqlite.pth").unlink()
    result = _start(site, "import agent_py_agent.__main__ as entry; "
                          "entry._cli_main = lambda argv: print(argv, __import__('sqlite3').sqlite_version) or 0; "
                          f"sys.exit(entry.main({command!r}))")
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(repr(command))


@pytest.mark.parametrize("source_id,installed,refused", [
    (_REPAIRED, True, False), (_BUILT_IN, True, True), (_BUILT_IN, False, False),
], ids=["repaired", "packaged_but_built_in", "development"])
def test_only_a_runtime_that_ships_the_module_is_refused(monkeypatch, source_id, installed, refused):
    monkeypatch.setattr(sqlite_repair, "loaded_sqlite_source_id", lambda: source_id)
    monkeypatch.setattr("importlib.metadata.distributions", lambda name: ["dist"] if installed else [])
    if not refused:
        assert sqlite_repair.refuse_unrepaired_sqlite(["gateway", "run"]) is None
        return
    with pytest.raises(SystemExit, match=_BUILT_IN):
        sqlite_repair.refuse_unrepaired_sqlite(["gateway", "run"])


def test_manifest_names_the_defect_of_the_loaded_library():
    manifest = runtime_manifest()
    fixed = sqlite_repair.close_race_fixed(sqlite_repair.loaded_sqlite_source_id())
    assert manifest["sqlite"]["close_race_fixed"] is fixed
    assert ("sqlite_close_race_affected" in manifest["warnings"]) is not fixed


@pytest.mark.parametrize("source_id", [_REPAIRED, _BUILT_IN])
def test_release_builder_checks_the_bundled_interpreter(tmp_path, source_id):
    python = tmp_path / "runtime/bin/python3"
    python.parent.mkdir(parents=True)
    python.write_text(f"#!/bin/sh\necho {shlex.quote(source_id)}\n")
    python.chmod(0o755)
    if source_id == _REPAIRED:
        assert build.require_repaired_sqlite(tmp_path) is None
        return
    with pytest.raises(ValueError, match="RELEASE_SQLITE_REPAIR_REQUIRED"):
        build.require_repaired_sqlite(tmp_path)
