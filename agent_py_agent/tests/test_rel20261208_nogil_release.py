"""rel/20261208 S4 F3：发行、部署只做自由线程（无 GIL）；运行中 GIL 被打开只告警。

背景（OPUS_FORENSIC_REPORT R1）：生产 Linux 跑的是 GIL 版 3.14.10（free_threaded_build=false、gil_enabled=true），
因为 build.py 的自由线程检查是可选参数、prepare_runtime.sh 接受任意 3.14 基座、发行指南允许复用上一版运行时。

复现方法:
    cd <worktree> && python -m pytest agent_py_agent/tests/test_rel20261208_nogil_release.py
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import shlex
import subprocess
import sys
import sysconfig
import tarfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import runtime_manifest as manifest_module
from agent_py_agent.cli import gateway_process
from agent_py_agent.tests._gateway_status_sampling import sample_status_once
from agent_py_agent.tests.test_gateway_admission_wait import _paths
from agent_py_agent.tests.test_private_release import (  # noqa: F401 - 复用原发行构建夹具
    _prepare_python_build,
    c4_build_case,
)
from agent_py_agent.tests.test_sync_local_runtime_identity import candidate  # noqa: F401 - 复用本机候选夹具
from scripts.private_release import build, installer

REPO = Path(__file__).resolve().parents[2]
FREE_THREADED_BUILD = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))


# ---------------------------------------------------------------------------------------------
# build.py：默认强制自由线程 ABI 且隔离启动 GIL 关闭；--require-free-threaded 仅为兼容参数
# ---------------------------------------------------------------------------------------------

# LLM: 只用 printf 合成探测结果，不执行伪运行时；版本与 MAGIC 取真值，只让 ABI/GIL 两项决定结果。
# 函数用途: 证明 GIL 运行时不传任何参数也在改动发行目录前被拒绝（旧版只有显式参数才检查）。
@pytest.mark.parametrize("abi,gil,disabled", [("-", "True", 0), ("t", "True", 1)], ids=["gil_build", "gil_forced_on"])
@pytest.mark.parametrize("flags", [[], ["--require-free-threaded"]], ids=["default", "compat_flag"])
def test_build_rejects_gil_runtime_by_default_before_mutating_bundle(tmp_path, monkeypatch, abi, gil, disabled, flags):
    bundle = tmp_path / "bundle"
    interpreter = bundle / "runtime/bin/python3"
    interpreter.parent.mkdir(parents=True)
    version = ".".join(map(str, sys.version_info[:3]))
    interpreter.write_text(f"#!/bin/sh\nprintf '%s\\n' {version} {importlib.util.MAGIC_NUMBER.hex()} {abi} {gil}\n")
    interpreter.chmod(0o755)
    output = tmp_path / "output"
    monkeypatch.setattr(sys, "argv", [
        "build.py", "--bundle", str(bundle), "--helpers", str(tmp_path), "--output", str(output),
        "--version", "test.nogil", "--base-commit", "fixture", "--source-sha256", "0" * 64, *flags,
    ])

    with pytest.raises(ValueError, match=rf"RELEASE_FREE_THREADING_REQUIRED.*Py_GIL_DISABLED={disabled}、GIL=True"):
        build.main()

    assert sorted(str(path.relative_to(bundle)) for path in bundle.rglob("*")) == [
        "runtime", "runtime/bin", "runtime/bin/python3",
    ]
    assert not output.exists()


# LLM: 真实 build.main 用当前 3.14t 解释器探测；只验证兼容参数不改变结果且清单布局是 python3.14t。
# 函数用途: 证明自由线程运行时照常出包，release.json 的 python_layout 带 t 后缀并能被安装器校验通过。
@pytest.mark.skipif(not FREE_THREADED_BUILD, reason="需要 free-threaded 构建")
@pytest.mark.parametrize("flags", [[], ["--require-free-threaded"]], ids=["default", "compat_flag"])
def test_build_accepts_free_threaded_runtime_and_writes_t_layout(c4_build_case, monkeypatch, flags):  # noqa: F811
    case = c4_build_case
    _prepare_python_build(case, case.package.parent.parent.name)
    monkeypatch.setattr(sys, "argv", [*sys.argv, *flags])
    assert build.main() == 0
    manifest = json.loads((case.root / "release.json").read_text())
    assert manifest["python_layout"] == f"python{sys.version_info.major}.{sys.version_info.minor}t"
    extracted = case.output / "extracted"
    with tarfile.open(case.output / "my-agent-test.cli-linux-x86_64.tar.gz") as archive:
        archive.extractall(extracted, filter="data")
    monkeypatch.setattr(installer.os, "uname", lambda: SimpleNamespace(machine="x86_64"))
    assert installer.verify(extracted / "bundle")["python_layout"] == manifest["python_layout"]


# ---------------------------------------------------------------------------------------------
# installer.verify：待安装载荷的 python_layout 必须是自由线程布局
# ---------------------------------------------------------------------------------------------

# LLM: 合成载荷只改清单布局字段；安装目录全程不存在，证明拒绝发生在任何切换之前。
# 函数用途: 证明 GIL 布局载荷被拒绝安装，自由线程布局与旧夹具（无布局字段）照常通过。
@pytest.mark.parametrize("layout,accepted", [
    ("python3.14", False), ("python3.13", False), ("python3.14t", True), ("python3.15t", True), (None, True),
])
def test_installer_only_installs_free_threaded_payload(tmp_path, monkeypatch, layout, accepted):
    from agent_py_agent.tests.test_private_release import _bundle

    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    bundle = _bundle(tmp_path / "bundle", "test.nogil", python_dir=layout or "python3.14")
    manifest = json.loads((bundle / "release.json").read_text())
    if layout is not None:
        manifest["python_layout"] = layout
    (bundle / "release.json").write_text(json.dumps(manifest))
    prefix = tmp_path / "install"
    if accepted:
        assert installer.verify(bundle)["version"] == "test.nogil"
        installer.install(bundle, prefix)
        assert (prefix / "current").resolve().name == "test.nogil"
        return
    with pytest.raises(ValueError, match=rf"RELEASE_FREE_THREADING_REQUIRED.*{layout}"):
        installer.verify(bundle)
    with pytest.raises(ValueError, match="RELEASE_FREE_THREADING_REQUIRED"):
        installer.install(bundle, prefix)
    assert not prefix.exists()


# ---------------------------------------------------------------------------------------------
# prepare_runtime.sh：基座必须自由线程；装完依赖后导入生产入口仍须 GIL 关闭
# ---------------------------------------------------------------------------------------------

_PREPARE_DRIVER = r'''import importlib, json, os, sys, sysconfig, types, warnings
args = sys.argv[1:]
isolated = args[:1] == ["-I"]
if isolated:
    args = args[1:]
with open(os.environ["S4_LOG"], "a") as stream:
    stream.write(json.dumps({"isolated": isolated, "args": args}) + "\n")
if args[:2] == ["-m", "pip"]:
    raise SystemExit(0)
assert args[0] == "-c", args
state = {"gil": os.environ.get("S4_GIL_AT_START") == "1"}
real_config_var = sysconfig.get_config_var
sysconfig.get_config_var = lambda name: int(os.environ["S4_ABI"]) if name == "Py_GIL_DISABLED" else real_config_var(name)
sys._is_gil_enabled = lambda: state["gil"]
for name in ("agent_py_agent", "psycopg"):
    module = types.ModuleType(name)
    module.__version__ = "fixture"
    module.pq = types.SimpleNamespace(__impl__=os.environ.get("PSYCOPG_IMPL"))
    sys.modules[name] = module
manifest = types.ModuleType("agent_py_agent.agent.common.runtime_manifest")
manifest.runtime_manifest = lambda: {"python": {"version": "3.14.4"},
                                     "sqlite": {"version": "3.53.1", "source_id": "fixture"}, "warnings": []}
sys.modules[manifest.__name__] = manifest
real_import_module = importlib.import_module
def import_module(name, package=None):
    if name.split(".")[0] not in {"agent_py_agent", "psycopg", "lark_oapi", "mcp", "PIL", "cryptography"}:
        return real_import_module(name, package)
    if name == os.environ.get("S4_GIL_ON_IMPORT"):
        state["gil"] = True
        warnings.warn(f"The global interpreter lock (GIL) has been enabled to load module '{name}._native', "
                      "which has not declared that it can run safely without the GIL.", RuntimeWarning)
    return sys.modules.setdefault(name, types.ModuleType(name))
importlib.import_module = import_module
exec(args[1])
'''


# LLM: 执行未改写的 prepare_runtime.sh；解释器换成记录参数的驱动，pip 恒成功，ABI/GIL 由环境变量合成，绝不联网。
# 函数用途: 提供运行脚本并返回结果与逐次解释器调用记录的入口。
@pytest.fixture
def prepare_run(tmp_path):
    root = tmp_path / "runtime build"
    for name in ("bin", "lib", "include", "share"):
        (root / name).mkdir(parents=True)
    driver = tmp_path / "driver.py"
    driver.write_text(_PREPARE_DRIVER)
    python = root / "bin/python3"
    python.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -I {shlex.quote(str(driver))} \"$@\"\n")
    python.chmod(0o755)
    log = tmp_path / "calls.jsonl"

    def run(abi="1", gil_at_start="0", gil_on_import=""):
        result = subprocess.run(
            ["bash", str(REPO / "scripts/private_release/prepare_runtime.sh"), str(root), str(tmp_path / "source")],
            env={**os.environ, "S4_LOG": str(log), "S4_ABI": abi, "S4_GIL_AT_START": gil_at_start,
                 "S4_GIL_ON_IMPORT": gil_on_import},
            capture_output=True, text=True, timeout=60,
        )
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return result, calls, root

    return run


# 函数用途: 证明非自由线程基座、或 -I 启动即开 GIL 的基座，在复制运行时与 pip 之前被拒绝。
@pytest.mark.parametrize("abi,gil_at_start", [("0", "1"), ("1", "1")], ids=["gil_build", "gil_on_at_start"])
def test_prepare_runtime_refuses_non_free_threaded_base_before_copy(prepare_run, abi, gil_at_start):
    result, calls, root = prepare_run(abi=abi, gil_at_start=gil_at_start)
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert "RELEASE_FREE_THREADING_REQUIRED" in result.stderr
    assert len(calls) == 1 and calls[0]["isolated"] and "Py_GIL_DISABLED" in calls[0]["args"][1]
    assert not (root / "bundle").exists()


# 函数用途: 证明装完依赖后的 -I 导入步骤覆盖 CLI/Gateway/飞书/Supervisor 入口，GIL 被重新打开时拒绝并点名模块。
@pytest.mark.parametrize("culprit", ["", "lark_oapi", "agent_py_agent.cli.gateway_process"])
def test_prepare_runtime_imports_entry_modules_and_refuses_reenabled_gil(prepare_run, culprit):
    result, calls, _root = prepare_run(gil_on_import=culprit)
    final = [call for call in calls if call["args"][0] == "-c" and "import_module" in call["args"][1]]
    assert len(final) == 1 and final[0]["isolated"]
    installs = [index for index, call in enumerate(calls) if call["args"][:3] == ["-m", "pip", "install"]]
    assert installs and calls.index(final[0]) > max(installs)
    for module in ("agent_py_agent.__main__", "agent_py_agent.cli.gateway_process", "agent_py_agent.cli.adapter",
                   "agent_py_agent.cli.supervisor", "lark_oapi", "psycopg.pq"):
        assert f'"{module}"' in final[0]["args"][1]
    if not culprit:
        assert result.returncode == 0, (result.stdout, result.stderr)
        assert "free_threading gil_enabled=False" in result.stdout
        return
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert f"RELEASE_FREE_THREADING_REQUIRED：导入 {culprit} 后 GIL 被重新打开" in result.stderr
    assert f"'{culprit}._native'" in result.stderr


# ---------------------------------------------------------------------------------------------
# sync_local_runtime.sh：Mac 本机候选运行时同样只接受自由线程且 GIL 关闭
# ---------------------------------------------------------------------------------------------

# LLM: 复用原候选夹具（伪 pip、伪安装前缀），只给真实 3.14t 解释器加 -X gil=1 强开 GIL；不触碰真实运行时。
# 函数用途: 证明 GIL 开启的候选在构建 wheel 之前被拒绝，不进入安装。
@pytest.mark.skipif(not FREE_THREADED_BUILD, reason="需要 free-threaded 构建")
def test_sync_local_runtime_refuses_gil_candidate_before_build(candidate, tmp_path):  # noqa: F811
    repo, runtime, _dist_info, env, _head = candidate
    python = runtime / "bin/python3"
    python.write_text(python.read_text().replace(f"exec {shlex.quote(sys.executable)} -IB",
                                                 f"exec {shlex.quote(sys.executable)} -X gil=1 -IB"))
    assert " -X gil=1 -IB " in python.read_text()
    before = (runtime / "my-agent-release.json").read_bytes()
    invocation = subprocess.run(["bash", str(REPO / "scripts/sync_local_runtime.sh"), str(runtime), str(repo)],
                                env=env, text=True, capture_output=True, timeout=30)
    assert invocation.returncode != 0
    assert "候选解释器不是自由线程构建" in invocation.stderr
    assert "Processing source checkout" not in invocation.stderr
    assert invocation.stdout == ""
    assert (runtime / "my-agent-release.json").read_bytes() == before


# ---------------------------------------------------------------------------------------------
# runtime_manifest：运行中 GIL 开启只告警（启动日志与 /status），不拒绝启动
# ---------------------------------------------------------------------------------------------

def _clean_static_manifest():
    return {
        "python": {"version": "3.14.4"},
        "sqlite": {"version": "3.53.1", "source_id": "fixture", "compile_options": ["THREADSAFE=1"],
                   "compile_options_sha256": "0" * 64, "wal_reset_fixed": True},
        "warnings": [],
    }


# LLM: 只替换静态清单和 GIL 现取函数；告警码只取决于实际 GIL，不取决于构建标志。
# 函数用途: 证明 python_gil_enabled 告警当且仅当 GIL 开启时出现，并让状态变为 warning、启动日志升级为 WARNING。
@pytest.mark.parametrize("gil_enabled", [True, False])
def test_runtime_manifest_warns_iff_gil_enabled(monkeypatch, caplog, capsys, gil_enabled):
    monkeypatch.setattr(manifest_module, "_static_manifest", _clean_static_manifest)
    monkeypatch.setattr(manifest_module, "_TRACEMALLOC_GUARD", None)
    monkeypatch.setattr(manifest_module.sys, "_is_gil_enabled", lambda: gil_enabled, raising=False)
    manifest = manifest_module.runtime_manifest()
    assert manifest["python"]["gil_enabled"] is gil_enabled
    assert ("python_gil_enabled" in manifest["warnings"]) is gil_enabled
    assert manifest["status"] == ("warning" if gil_enabled else "ok")
    assert ("python_gil_enabled" in manifest_module.runtime_manifest_status()["warnings"]) is gil_enabled
    with caplog.at_level(logging.INFO, logger=gateway_process.__name__):
        gateway_process._record_runtime_manifest()
    record = next(record for record in caplog.records if hasattr(record, "runtime_manifest"))
    assert record.levelno == (logging.WARNING if gil_enabled else logging.INFO)
    line = "warnings=python_gil_enabled" if gil_enabled else "warnings=none"
    assert f"[gateway-runtime-manifest] python=3.14.4 sqlite=3.53.1 {line}" in capsys.readouterr().out


# 函数用途: 证明 /status 页的 runtime_manifest 带出 GIL 告警，页面照常 200。
def test_status_page_carries_gil_warning(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest_module.sys, "_is_gil_enabled", lambda: True, raising=False)
    paths = _paths(tmp_path)
    for folder in (paths.inbox, paths.processing):
        folder.mkdir(parents=True)
    paths.state.write_text(json.dumps({"status": "running", "pid": os.getpid(), "started_at": time.time()}))
    sent = []
    sample_status_once(SimpleNamespace(_send_json=lambda status, body: sent.append((status, body))),
                       SimpleNamespace(paths=paths))
    status, body = sent[-1]
    assert status == 200
    assert body["runtime_manifest"]["python"]["gil_enabled"] is True
    assert "python_gil_enabled" in body["runtime_manifest"]["warnings"]
