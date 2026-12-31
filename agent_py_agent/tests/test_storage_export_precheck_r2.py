"""仅检查停服前的公开提示；只传合成记录，不访问进程、服务或数据库。"""
import json
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.common.runtime_launch_paths import RuntimeLayout
from agent_py_agent.agent.common.runtime_process_discovery import FenceResult, RuntimeProcess
from agent_py_agent.agent.io.readonly_sqlite import _WalCoverageUnavailable
from agent_py_agent.cli import storage_export as cli


def test_old_counts_use_only_predeclared_folder_names():
    base = Path("/synthetic")
    releases = base / "releases"
    layout = RuntimeLayout(base / "runtime-now", base, releases, known=(base / "runtime-one", releases / "v2"))
    old = (
        RuntimeProcess(31, 101, Path("v2"), "old_runtime", "exec_path"),
        RuntimeProcess(32, 102, Path("runtime-one"), "old_runtime", "exec_path"),
        RuntimeProcess(33, 103, Path("v2"), "old_runtime", "mapped_file"),
        RuntimeProcess(34, 104, None, "old_runtime", "inventory"),
        RuntimeProcess(35, 105, Path(layout.target.name), "old_runtime", "started_before_release"),
    )
    scan = FenceResult("old_runtime_alive", old=old)
    accepted, note = cli._precheck(scan, Path(layout.target.name), 36, (), layout=layout)
    assert accepted is None
    assert note == ("仍有 5 个旧版或更新前启动的进程（PID 31、32、33、34、35），实际版本未核实。"
                    "按目录统计：runtime-one 1 个、v2 2 个、未知版本 2 个。请管理员核对聊天窗口或后台会话。")


def test_no_version_catalog_means_unknown():
    layout = RuntimeLayout(Path("/synthetic/runtime-now"), Path("/synthetic"))
    old = RuntimeProcess(31, 101, None, "old_runtime", "exec_path")
    scan = FenceResult("old_runtime_alive", old=(old,))
    accepted, note = cli._precheck(scan, Path(layout.target.name), 36, (), layout=layout)
    assert accepted is None and "未知版本 1 个" in note


def test_wal_notice_reports_an_unchanged_gateway_and_unknown_progress(capsys):
    note = cli._progress_notice(_WalCoverageUnavailable())
    args = SimpleNamespace(json=True, package=True)
    cli._emit(args, "discover", "discover_failed", code="OWNER_STATE_EXPORT_FENCE_UNCERTAIN",
              gateway="unchanged", pending=None, note=note)
    row = json.loads(capsys.readouterr().out)
    assert row["gateway"] == "unchanged" and row["pending"] is None
    assert "本次未停止任何服务" in row["message"] and "进度库读取时缺少日志或索引" in row["message"]
    assert "本次未安装更新" in row["message"]


def test_general_unavailability_keeps_the_existing_notice():
    assert cli._progress_notice(BlockingIOError()) == "请管理员核实当前版本的导回进度。"
