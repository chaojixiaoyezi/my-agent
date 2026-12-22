"""随包 SQLite/JSON 修复模块：启动钩子只认自己的库文件，没生效时 my-agent 说清楚并停下，出包前也会查。

SQLite 的修复（关文件时不再抹掉别的线程的锁）由 scripts/build_sqlite_module.py 编译时跑上游的竞态测试证明，这里不重复；
JSON 编码器的修复由本文件最后一个用例证明：换回解释器自带的 _json，子进程几秒内就段错误。
"""
from __future__ import annotations

import subprocess
import sys
from importlib.metadata import distributions
from pathlib import Path

import pytest

from agent_py_agent.agent.common import native_repairs
from agent_py_agent.agent.common.runtime_manifest import runtime_manifest
from scripts.private_release import build

_REPO = Path(__file__).resolve().parents[2]
_HOOK = _REPO / "scripts/sqlite_module/my_agent_sqlite/__init__.py"
_REPAIRED = next(iter(native_repairs.REPAIRED_SQLITE_SOURCE_IDS))
_BUILT_IN = "2026-05-05 10:34:17 c88b22011a54b4f6fbd149e9f8e4de77658ce58143a1af0e3785e4e6475127e9"


@pytest.fixture
def site(tmp_path):
    """装了修复模块的 site 目录；库文件由各用例自己决定放什么。"""
    (tmp_path / "my_agent_sqlite").mkdir()
    (tmp_path / "my_agent_sqlite/__init__.py").write_text(_HOOK.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "0_my_agent_sqlite.pth").write_text("import my_agent_sqlite\n")
    info = tmp_path / "my_agent_sqlite-3.53.1.2.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.4\nName: my-agent-sqlite\nVersion: 3.53.1.2\n")
    return tmp_path


# -S：不让测试解释器自己装的修复模块先占位；site 目录由探针显式加入，和正常启动走同一段 .pth 逻辑。
def _start(site, code):
    boot = f"import site, sys; sys.path.insert(0, {str(_REPO)!r}); site.addsitedir({str(site)!r}); "
    return subprocess.run([sys.executable, "-I", "-B", "-S", "-c", boot + code], capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("module", ["_sqlite3", "_json"])
def test_broken_library_fails_the_import_instead_of_falling_back(site, module):
    result = _start(site, f"import {module}")
    assert result.returncode == 1
    assert "ImportError" in result.stderr and f"my_agent_sqlite/{module}" in result.stderr


@pytest.mark.parametrize("damage", ["library", "hook", "package"])
def test_every_command_stops_with_one_sentence_when_the_module_is_not_in_use(site, damage):
    if damage != "library":  # 库文件从未放进来，本身就是坏的；另外两种坏法连钩子都没有生效。
        (site / "0_my_agent_sqlite.pth").unlink()
    if damage == "package":
        (site / "my_agent_sqlite/__init__.py").unlink()
    result = _start(site, "from agent_py_agent.__main__ import main; sys.exit(main(['--version']))")
    assert result.returncode == 1 and result.stdout == ""
    assert result.stderr.startswith("NATIVE_REPAIR_NOT_LOADED") and "请重新安装" in result.stderr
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


@pytest.mark.parametrize("source_id,json_fixed,installed,refused", [
    (_REPAIRED, True, True, False), (_BUILT_IN, True, True, True), (_REPAIRED, False, True, True), (_BUILT_IN, False, False, False),
], ids=["repaired", "sqlite_built_in", "json_built_in", "development"])
def test_only_a_runtime_that_ships_the_module_is_refused(monkeypatch, source_id, json_fixed, installed, refused):
    monkeypatch.setattr(native_repairs, "loaded_sqlite_source_id", lambda: source_id)
    monkeypatch.setattr(native_repairs, "json_race_fixed", lambda: json_fixed)
    monkeypatch.setattr("importlib.metadata.distributions", lambda name: ["dist"] if installed else [])
    if not refused:
        assert native_repairs.refuse_unrepaired_runtime(["gateway", "run"]) is None
        return
    with pytest.raises(SystemExit, match="NATIVE_REPAIR_NOT_LOADED"):
        native_repairs.refuse_unrepaired_runtime(["gateway", "run"])


# 钩子之前就导入了 json 的进程，手里拿的仍是自带的编码器；补装钩子后 _json 换了也不算数。
def test_json_imported_before_the_hook_counts_as_unrepaired(monkeypatch):
    import json.encoder

    repaired = type(sys)("_json")
    repaired.gh_116738, repaired.make_encoder = 1, object()
    monkeypatch.setitem(sys.modules, "_json", repaired)
    monkeypatch.setattr(native_repairs.sysconfig, "get_config_var", lambda name: 1)
    assert native_repairs.json_race_fixed() is False
    monkeypatch.setattr(json.encoder, "c_make_encoder", repaired.make_encoder)
    assert native_repairs.json_race_fixed() is True


def test_manifest_names_the_defects_of_the_loaded_modules():
    manifest = runtime_manifest()
    fixed = native_repairs.close_race_fixed(native_repairs.loaded_sqlite_source_id())
    assert manifest["sqlite"]["close_race_fixed"] is fixed
    assert ("sqlite_close_race_affected" in manifest["warnings"]) is not fixed
    assert manifest["python"]["json_dumps_race_fixed"] is native_repairs.json_race_fixed()
    assert ("json_dumps_race_affected" in manifest["warnings"]) is not native_repairs.json_race_fixed()


@pytest.mark.parametrize("source_id,json_repaired,accepted", [
    (_REPAIRED, True, True), (_BUILT_IN, True, False), (_REPAIRED, False, False)])
def test_release_builder_checks_the_bundled_interpreter(tmp_path, source_id, json_repaired, accepted):
    python = tmp_path / "runtime/bin/python3"
    python.parent.mkdir(parents=True)
    python.write_text(f"#!/bin/sh\nprintf '%s\\n' '{source_id}' {json_repaired}\n")
    python.chmod(0o755)
    if accepted:
        assert build.require_repaired_modules(tmp_path) is None
        return
    with pytest.raises(ValueError, match="RELEASE_NATIVE_REPAIR_REQUIRED"):
        build.require_repaired_modules(tmp_path)


_JSON_RACE = """
import json, threading, time
state = {'updated_at': 1.5, 'counts': {'a': 1}, 'events': [{'t': i} for i in range(20)]}
end = time.monotonic() + 5
def write():
    while time.monotonic() < end:
        state['updated_at'] = time.time()
        state['events'].append({'t': time.time()})
        state['events'].pop(0)
def read():
    while time.monotonic() < end:
        json.dumps(state)
threads = [threading.Thread(target=work) for work in (write, read, read)]
[thread.start() for thread in threads]
[thread.join() for thread in threads]
print('alive')
"""


@pytest.mark.skipif(not any(distributions(name="my-agent-sqlite")),
                    reason="运行时没装 my_agent_sqlite：解释器自带的 _json 在这里会段错误，这是上游 3.14 的已知缺陷")
def test_json_dumps_survives_another_thread_changing_the_object():
    result = subprocess.run([sys.executable, "-I", "-X", "gil=0", "-c", _JSON_RACE], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0 and result.stdout == "alive\n", result.returncode
