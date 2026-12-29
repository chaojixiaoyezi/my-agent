"""服务路径复现。用 --runxfail 查看原始失败，修复时移除相应的严格预期失败标记。"""

import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.display_archive import (
    archive_display_rows,
    read_display_archive_page,
)
from agent_py_agent.agent.user_space import storage_control
from agent_py_agent.agent.user_space.fr_export_old import FrozenReaders
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.agent.user_space.run_workspace import (
    EnsureRunWorkspaceRequest,
    ensure_run_workspace,
)
from agent_py_agent.cli.resume_loop import _load_task_facts
from agent_py_agent.tests import test_storage_wiring as wiring
from agent_py_agent.tests.test_fr_monitor_run_pack import R1208, _store
from agent_py_agent.tests.test_storage_enabled import _finish, _seed

KEPT_VIEW = False


_READ_PAGE = """
import json, sys
from pathlib import Path
from types import SimpleNamespace
from agent_py_agent.agent.conversation import display_archive as old

assert Path(old.__file__).resolve().is_relative_to(Path.cwd())
for channel, root, ref in json.load(sys.stdin):
    store = SimpleNamespace(storage=SimpleNamespace(root=Path(root)))
    try:
        page = old.read_display_archive_page(store, ref, 1)
    except old.DisplayArchiveError as exc:
        print(channel, exc.code)
    else:
        print(channel, "".join(row["text"] for row in page["rows"]))
"""


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="导回已交接，旧版却无法打开未过期的展示原文")
def test_handoff_keeps_display_pages_readable(tmp_path, monkeypatch, capsys):
    # 只借用安装身份、停服和进程盘点替身。启用真实迁移域，两个会话共用一次全户交接。
    domains = storage_control.ENABLED
    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    monkeypatch.setattr(storage_control, "ENABLED", domains)
    home = ensure_my_agent_home(ctx.home)
    owners = {"local": OwnerIdentity.local_main(), "feishu": OwnerIdentity.provider_user("feishu", "ou_monitor")}
    paths = {name: home_paths_with_owner(home, ensure_owner_home(ctx.home, who)) for name, who in owners.items()}
    for owner in paths.values():
        _seed(owner.owner_home_dir)
    _finish(ctx.runner)
    records = []
    for channel, owner in paths.items():
        store, thread = _store(owner, channel, owners[channel])
        ref = archive_display_rows(SimpleNamespace(conversation_store=store), thread_id=thread,
                                   rows=[{"text": "文" * 12000 + channel}])
        assert read_display_archive_page(store, ref, 1)["rows"][0]["text"] == channel
        records.append((channel, str(store.storage.root), ref))
    result = wiring.main(["storage", "export-back", "--all", "--json"])
    receipt = json.loads(capsys.readouterr().out.splitlines()[-1])
    if result or (receipt["step"], receipt["reason"]) != ("handoff", "ok"):
        pytest.fail(str(receipt))
    with storage_control.snapshot(ctx.home) as db:
        if storage_control.read(db, "handoff")["owners"] != 2:
            pytest.fail("两户没有完成同一次导回")
    releases = ("1626f8f7b1a8c9c43f34fed8631aae9dfa36d4f8", R1208)
    seen = {}
    with FrozenReaders() as readers:
        for release in releases:
            tree, env = readers._tree(release)
            proc = subprocess.run([sys.executable, "-B", "-c", _READ_PAGE], cwd=tree, env=env,
                                  input=json.dumps(records), text=True, capture_output=True, check=True, timeout=90)
            seen[release[:9]] = proc.stdout.splitlines()
    assert seen == {r[:9]: ["local local", "feishu feishu"] for r in releases}


@pytest.mark.parametrize("channel", ["local", "feishu"])
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="手动续跑把数据根链接下的本人任务误判为不存在")
def test_resume_through_linked_data_root(tmp_path, channel):
    actual = tmp_path.resolve() / "disk"
    actual.mkdir()
    entry = tmp_path / "data"
    entry.symlink_to(actual, target_is_directory=True)
    base = ensure_my_agent_home(entry)
    who = OwnerIdentity.local_main() if channel == "local" else OwnerIdentity.provider_user("feishu", "ou_monitor")
    home = home_paths_with_owner(base, ensure_owner_home(base.root, who))
    agent = SimpleNamespace(home_paths=home)
    paths = ensure_run_workspace(EnsureRunWorkspaceRequest(
        home=home.owner_home_dir, template="runs/{date}/letter", task_name="来信", user_prompt="整理来信",
        task_id="letter", run_id="run-letter", request_id="request-letter",
        owner_id=home.owner_id, owner_home=str(home.owner_home_dir),
    ))
    alias = entry / paths.root.relative_to(actual)
    if not alias.samefile(paths.root) or _load_task_facts(agent, str(paths.root))["task_id"] != "letter":
        pytest.fail("原目录未就绪")
    facts = _load_task_facts(agent, str(alias))
    assert facts and facts["task_id"] == "letter"
