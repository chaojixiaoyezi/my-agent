"""没有工具输出的普通运行包由真实导回入口还原成旧版可读成员。"""

import json
import subprocess
import sys

import pytest

from agent_py_agent.agent.user_space import fr_export_old
from agent_py_agent.agent.user_space.fr_export_old import FrozenReaders
from agent_py_agent.agent.user_space.run_dir_pack import read_packed_run_files
from agent_py_agent.tests.test_fr_monitor_run_pack import (
    CHANNELS,
    R1208,
    _bodies,
    _maintain,
    _run,
    _toy_env,
)

_READ_1208 = """
import json, sys
from pathlib import Path
from agent_py_agent.agent.user_space import home_runtime_query as old

assert Path(old.__file__).resolve().is_relative_to(Path.cwd())
path = Path(sys.argv[1]) / 'work/state.json'
row = old._task_workspace_payload(path)
assert not row['state_load_error'] and not row['workspace_load_error'], row
print(json.dumps([row['state'].get('status'), row['workspace'].get('run_id')]))
"""


def _packed_nontool(tmp_path, monkeypatch, channel):
    ctx, env, wiring = _toy_env(tmp_path, monkeypatch, channel)
    wiring.finish(ctx)
    task, root = _run(env, 712)
    before = _bodies(root)
    assert "work/state.json" in before and "work/run_workspace.json" in before
    assert not any(path.startswith("work/blobs/tool_outputs/") for path in before)
    assert _maintain(env)["packed_runs"] == 1 and not root.exists()
    packed = read_packed_run_files([root / name for name in before])
    assert packed == {root / name: member[0] for name, member in before.items()}
    assert json.loads(packed[root / "work/state.json"])["status"] == "DONE"
    assert json.loads(packed[root / "work/run_workspace.json"])["run_id"] == task
    return ctx, env, wiring, task, root, before


@pytest.mark.parametrize("installed", [False, True], ids=["checkout", "installed"])
@pytest.mark.parametrize("channel", CHANNELS)
def test_1208_reads_nontool_pack_after_export_back(tmp_path, monkeypatch, capsys, channel, installed):
    ctx, env, wiring, task, root, before = _packed_nontool(tmp_path, monkeypatch, channel)
    with monkeypatch.context() as patch:
        if installed:  # 安装包旁边没有 Git 历史；导回照样完成，真正的 1208 照样读得到。
            patch.setattr(fr_export_old, "_CHECKOUT", tmp_path / "site-packages")
        result = wiring.main(["storage", "export-back", "--all", "--json"])
    receipt = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result == 0 and receipt["step"] == "handoff", receipt
    with FrozenReaders() as readers:
        tree, child_env = readers._tree(R1208)
        read = subprocess.run(
            [sys.executable, "-B", "-X", "gil=0", "-c", _READ_1208, str(root)],
            cwd=tree, env=child_env, text=True, capture_output=True, timeout=90,
        )
    assert read.returncode == 0, read.stderr
    assert json.loads(read.stdout) == ["DONE", task]
    assert _bodies(root) == before
    owner = wiring.LOCAL if channel == "local" else wiring.USER
    assert wiring.markers(env.root) == ctx.before[owner]
    wiring.finish(ctx)
    assert _bodies(root) == before
    assert read_packed_run_files([root / "work/state.json"])[root / "work/state.json"] == before["work/state.json"][0]


def test_nontool_export_preserves_an_existing_same_run_document(tmp_path, monkeypatch, capsys):
    _, env, wiring, _, root, before = _packed_nontool(tmp_path, monkeypatch, "local")
    path = root / "work/task.yaml"
    root.mkdir(mode=0o700)
    path.parent.mkdir(mode=0o700)
    own_review = before["work/task.yaml"][0] + b"\n# This local owner reviewed the task.\n"
    path.write_bytes(own_review)
    path.chmod(0o600)
    inode = path.stat().st_ino
    result = wiring.main(["storage", "export-back", "--all", "--json"])
    receipt = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result == 1 and receipt["code"] == "EXPORT_DOMAIN_CONFLICT", receipt
    assert receipt["source_issue"] == {
        "code": "EXPORT_DOMAIN_CONFLICT", "relative": path.relative_to(env.root).as_posix(), "count": 1,
    }
    assert path.read_bytes() == own_review and path.stat().st_ino == inode
    assert wiring.markers(env.root)[0] == "3"
